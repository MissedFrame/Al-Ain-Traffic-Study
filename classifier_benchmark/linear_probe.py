"""Train and cross-validate a logistic-regression head on cached crop embeddings.

The independent unit is the vehicle: one human label per track reaches all of
that track's views, a track never has views on both sides of a fold, and every
track weighs the same within its class however many views it has.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
import json
import os
from pathlib import Path
from typing import Any
import warnings

import numpy
from sklearn.dummy import DummyClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import StratifiedGroupKFold
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import Normalizer, StandardScaler

from classifier_benchmark import contract
from classifier_benchmark.crop_classifiers import manifest_views, view_prediction
from dataset_tools.paths import safe_file
from dataset_tools.validation import file_sha256

EMBEDDINGS_DIRECTORY = 'embeddings'
EMBEDDINGS_SCRIPT = 'scripts/benchmark-embed-crops.py'


@dataclass(frozen=True)
class EmbeddingTable:
    views: list[tuple[str, str]]
    embeddings: numpy.ndarray
    provenance: dict[str, Any]


@dataclass(frozen=True)
class LabelledSource:
    manifest: dict[str, Any]
    table: EmbeddingTable
    labels: dict[str, dict[str, str]]


@dataclass(frozen=True)
class ProbeViews:
    features: numpy.ndarray
    class_codes: list[str]
    dataset_ids: list[str]
    track_ids: list[str]
    view_ids: list[str]

    @property
    def groups(self) -> list[str]:
        return [f'{dataset_id}/{track_id}' for dataset_id, track_id in zip(self.dataset_ids, self.track_ids, strict=True)]


@dataclass(frozen=True)
class ProbeOutcome:
    probabilities: numpy.ndarray
    predicted: numpy.ndarray
    report: dict[str, Any]


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def embeddings_path(dataset_directory: Path, model_name: str) -> Path:
    return Path(dataset_directory) / EMBEDDINGS_DIRECTORY / f'{model_name}.npz'


def save_embeddings(dataset_directory: Path, model_name: str, *, views: Sequence[tuple[str, str]], embeddings: numpy.ndarray,
                    crop_sha256: Sequence[str], provenance: dict[str, Any]) -> Path:
    _require(embeddings.ndim == 2 and len(views) == len(crop_sha256) == embeddings.shape[0],
             'Embeddings need one row and one crop hash per view')
    _require(bool(numpy.isfinite(embeddings).all()), 'The model returned an embedding that is not finite')
    path = embeddings_path(dataset_directory, model_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + '.partial')
    with partial.open('wb') as stream:
        numpy.savez(stream, embeddings=embeddings.astype(numpy.float32),
                    track_ids=numpy.asarray([track_id for track_id, _ in views], dtype=numpy.str_),
                    view_ids=numpy.asarray([view_id for _, view_id in views], dtype=numpy.str_),
                    crop_sha256=numpy.asarray(crop_sha256, dtype=numpy.str_),
                    provenance=numpy.asarray(json.dumps(provenance, allow_nan=False)))
    os.replace(partial, path)
    return path


def load_embeddings(dataset_directory: Path, model_name: str, manifest: dict[str, Any]) -> EmbeddingTable:
    """Read the cache only while it still describes exactly the crops of the manifest."""
    path = embeddings_path(dataset_directory, model_name)
    _require(path.is_file(), f'No cached {model_name} embeddings in {path.parent}; run {EMBEDDINGS_SCRIPT} first')
    with numpy.load(path, allow_pickle=False) as stored:
        views = list(zip(stored['track_ids'].tolist(), stored['view_ids'].tolist(), strict=True))
        embeddings = stored['embeddings']
        crop_hashes = stored['crop_sha256'].tolist()
        provenance = json.loads(str(stored['provenance']))
    expected = manifest_views(manifest)
    current = (views == [(track_id, view_id) for track_id, view_id, _ in expected] and embeddings.shape[0] == len(views)
               and all(file_sha256(safe_file(Path(dataset_directory), relative)) == crop_hash
                       for (_, _, relative), crop_hash in zip(expected, crop_hashes, strict=True)))
    _require(current, f'Cached {model_name} embeddings no longer match the crops of the manifest; '
                      f'run {EMBEDDINGS_SCRIPT} again')
    return EmbeddingTable(views=views, embeddings=embeddings, provenance=provenance)


def collect_labelled_views(sources: Sequence[LabelledSource]) -> tuple[ProbeViews, dict[str, dict[str, int]]]:
    """Give each classified track's label to all of its views and count the tracks left out."""
    features, class_codes, dataset_ids, track_ids, view_ids = [], [], [], [], []
    coverage: dict[str, dict[str, int]] = {}
    for source in sources:
        dataset_id = source.manifest['dataset_id']
        _require(dataset_id not in coverage, f'Dataset {dataset_id} was given twice')
        statuses = Counter(source.labels[track['track_id']]['status'] if track['track_id'] in source.labels else None
                           for track in source.manifest['tracks'])
        coverage[dataset_id] = {'tracks': len(source.manifest['tracks']),
                                'classified': sum(statuses[status] for status in contract.CLASSIFIED_STATUSES),
                                'unresolved': statuses['unresolved'], 'not_applicable': statuses['not_applicable'],
                                'without_a_label_row': statuses[None]}
        for (track_id, view_id), embedding in zip(source.table.views, source.table.embeddings, strict=True):
            row = source.labels.get(track_id)
            if row is not None and row['status'] in contract.CLASSIFIED_STATUSES:
                features.append(embedding)
                class_codes.append(row['capture_class'])
                dataset_ids.append(dataset_id)
                track_ids.append(track_id)
                view_ids.append(view_id)
    _require(len(features) > 0, 'No track carries a reviewed or adjudicated capture class')
    return ProbeViews(features=numpy.asarray(features, dtype=numpy.float32), class_codes=class_codes,
                      dataset_ids=dataset_ids, track_ids=track_ids, view_ids=view_ids), coverage


def fold_assignment(views: ProbeViews, *, folds: int, seed: int, leave_one_dataset_out: bool) -> tuple[numpy.ndarray, int]:
    """Return the held-out fold of every view, and how many folds there are."""
    if leave_one_dataset_out:
        datasets = sorted(set(views.dataset_ids))
        _require(len(datasets) >= 2, 'Leaving one dataset out needs at least two datasets')
        return numpy.asarray([datasets.index(dataset_id) for dataset_id in views.dataset_ids]), len(datasets)
    _require(isinstance(folds, int) and folds >= 2, 'folds must be an integer of at least two')
    groups = views.groups
    track_count = len(set(groups))
    _require(track_count >= 2, 'Grouped cross-validation needs at least two labelled tracks')
    folds_used = min(folds, track_count)
    splitter = StratifiedGroupKFold(n_splits=folds_used, shuffle=True, random_state=seed)
    assignment = numpy.empty(len(groups), dtype=numpy.int64)
    with warnings.catch_warnings():
        # The report already names every class with fewer tracks than folds.
        warnings.simplefilter('ignore', UserWarning)
        for fold, (_, held_out) in enumerate(splitter.split(views.features, views.class_codes, groups)):
            assignment[held_out] = fold
    return assignment, folds_used


def track_balanced_weights(class_codes: Sequence[str], groups: Sequence[str]) -> numpy.ndarray:
    """Weigh views so that every class counts the same, and every track the same within its class."""
    views_of_track = Counter(groups)
    tracks_of_class = Counter(code for _, code in set(zip(groups, class_codes, strict=True)))
    track_count = len(views_of_track)
    return numpy.asarray([track_count / (len(tracks_of_class) * tracks_of_class[code] * views_of_track[group])
                          for code, group in zip(class_codes, groups, strict=True)])


def _fit_head(features: numpy.ndarray, class_codes: list[str], groups: list[str], *, inverse_regularisation: float, seed: int):
    if len(set(class_codes)) == 1:
        return DummyClassifier(strategy='prior').fit(features, class_codes)
    head = make_pipeline(Normalizer(), StandardScaler(),
                         LogisticRegression(C=inverse_regularisation, max_iter=2000, random_state=seed))
    return head.fit(features, class_codes, logisticregression__sample_weight=track_balanced_weights(class_codes, groups))


def cross_validate(views: ProbeViews, label_space: Sequence[str], *, folds: int, seed: int, minimum_tracks_per_class: int,
                   inverse_regularisation: float, leave_one_dataset_out: bool) -> ProbeOutcome:
    """Predict every labelled view with a head that never saw its track, and report what could not be trained."""
    _require(set(views.class_codes) <= set(label_space), 'A label is outside the label space')
    _require(isinstance(minimum_tracks_per_class, int) and minimum_tracks_per_class >= 1,
             'minimum_tracks_per_class must be a positive integer')
    groups = views.groups
    class_codes = numpy.asarray(views.class_codes)
    group_names = numpy.asarray(groups)
    tracks_per_class = Counter(code for _, code in set(zip(groups, views.class_codes, strict=True)))
    trained_classes = [code for code in label_space if tracks_per_class[code] >= minimum_tracks_per_class]
    _require(len(trained_classes) > 0, f'No capture class has at least {minimum_tracks_per_class} labelled tracks to train on')
    trainable = numpy.isin(class_codes, trained_classes)
    assignment, folds_used = fold_assignment(views, folds=folds, seed=seed, leave_one_dataset_out=leave_one_dataset_out)

    probabilities = numpy.zeros((len(groups), len(label_space)))
    predicted = numpy.zeros(len(groups), dtype=bool)
    fold_reports = []
    for fold in range(folds_used):
        held_out = assignment == fold
        training = ~held_out & trainable
        classes_in_training = [code for code in label_space if code in set(class_codes[training].tolist())]
        fold_reports.append({
            'fold': fold, 'held_out_datasets': sorted({views.dataset_ids[index] for index in numpy.flatnonzero(held_out)}),
            'held_out_tracks': len(set(group_names[held_out].tolist())), 'held_out_views': int(held_out.sum()),
            'training_tracks': len(set(group_names[training].tolist())), 'training_views': int(training.sum()),
            'classes_in_training': classes_in_training,
            'trained_classes_missing_from_training': [code for code in trained_classes if code not in classes_in_training]})
        if not training.any():
            continue
        head = _fit_head(views.features[training], class_codes[training].tolist(), group_names[training].tolist(),
                         inverse_regularisation=inverse_regularisation, seed=seed)
        columns = [label_space.index(code) for code in head.classes_]
        probabilities[numpy.ix_(numpy.flatnonzero(held_out), columns)] = head.predict_proba(views.features[held_out])
        predicted |= held_out

    winners = numpy.asarray(label_space)[probabilities.argmax(axis=1)]
    correct = predicted & (winners == class_codes)
    report = {
        'unit': 'track', 'tracks': len(set(groups)), 'views': len(groups),
        'cross_validation': 'leave_one_dataset_out' if leave_one_dataset_out else 'stratified_group_k_fold',
        'folds_requested': None if leave_one_dataset_out else folds, 'folds_used': folds_used, 'seed': seed,
        'minimum_tracks_per_class': minimum_tracks_per_class, 'inverse_regularisation': inverse_regularisation,
        'class_weighting': 'every_class_equal_and_every_track_equal_within_its_class',
        'labelled_tracks_per_class': {code: tracks_per_class[code] for code in label_space},
        'trained_classes': trained_classes,
        'classes_with_too_few_tracks': {code: tracks_per_class[code] for code in label_space
                                        if 0 < tracks_per_class[code] < minimum_tracks_per_class},
        'classes_without_tracks': [code for code in label_space if tracks_per_class[code] == 0],
        'folds': fold_reports,
        'views_without_a_prediction': int((~predicted).sum()),
        'view_level_out_of_fold': {
            'note': 'Counted per view before any vote. Views of classes the head could not train on count as wrong. '
                    'Track-level accuracy comes from the common scorer.',
            'views': int(predicted.sum()), 'correct': int(correct.sum()),
            'per_class': {code: {'views': int((predicted & (class_codes == code)).sum()),
                                 'correct': int((correct & (class_codes == code)).sum())}
                          for code in label_space if tracks_per_class[code] > 0}},
    }
    return ProbeOutcome(probabilities=probabilities, predicted=predicted, report=report)


def probe_predictions(manifest: dict[str, Any], views: ProbeViews, outcome: ProbeOutcome, *, run_id: str,
                      label_space: Sequence[str], model: dict[str, Any]) -> dict[str, Any]:
    """Shape one dataset's out-of-fold probabilities as a predictions file of the benchmark contract."""
    tracks: dict[str, list[dict[str, Any]]] = {}
    for index in numpy.flatnonzero(outcome.predicted):
        if views.dataset_ids[index] != manifest['dataset_id']:
            continue
        scores = dict(zip(label_space, outcome.probabilities[index].tolist(), strict=True))
        tracks.setdefault(views.track_ids[index], []).append(view_prediction(views.view_ids[index], scores))
    return {'schema_version': 1, 'dataset_id': manifest['dataset_id'], 'run_id': run_id, 'model': model,
            'label_space': list(label_space), 'tracks': tracks}
