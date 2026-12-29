"""Fit the trained head of the zero-shot classifier on labelled benchmark datasets.

A labelled track gives its label to the views the recording classifier itself would choose and crop from the
video, so the head is fitted on the same pictures it later reads. A track labelled as showing no vehicle is
fitted as a class of its own, and an unresolved track is left out.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
import json
import os
from pathlib import Path
from typing import Any

import numpy

from classifier_benchmark import contract, extraction
from dataset_tools.validation import file_sha256
from study_classification import zero_shot_head, zero_shot_policy
from study_classification.zero_shot_scorer import SIGLIP2

EMBEDDING_BATCH_CROPS = 16
MAX_ITERATIONS = 3000


@dataclass(frozen=True)
class LabelledViews:
    """The picture embeddings of one dataset's labelled tracks, one row per chosen view."""
    dataset_id: str
    embeddings: numpy.ndarray
    track_ids: list[str]
    class_codes: list[str]
    provenance: dict[str, Any]


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def training_classes(labels: dict[str, dict[str, str]]) -> dict[str, str]:
    """Return the class each labelled track is fitted as: its capture class, or the no-vehicle class for scenery."""
    classes = {}
    for track_id, row in labels.items():
        if row['status'] in contract.CLASSIFIED_STATUSES:
            classes[track_id] = row['capture_class']
        elif row['status'] == 'not_applicable':
            classes[track_id] = zero_shot_head.NOT_A_VEHICLE
    return classes


def chosen_crops(run: extraction.StageOneRun, manifest: dict[str, Any], track_ids: set[str]) -> dict[int, list[tuple[str, tuple[int, int, int, int]]]]:
    """Map each frame to the (track, pixel bounds) crops the recording classifier would cut for the given tracks."""
    width, height = manifest['source']['width'], manifest['source']['height']
    elapsed = extraction.elapsed_microseconds(run)
    wanted_tracks = {track['source_track_id']: track['track_id'] for track in manifest['tracks'] if track['track_id'] in track_ids}
    observations = defaultdict(list)
    for frame in run.frames:
        for item in frame.objects:
            left, top, right, bottom = item.box
            if item.confirmed and item.source_track_id in wanted_tracks and left < right and top < bottom:
                observations[item.source_track_id].append((frame.frame_index, elapsed[frame.frame_index], item.box))
    crops = defaultdict(list)
    for source_track_id, track_observations in observations.items():
        for frame_index, _, (left, top, right, bottom) in zero_shot_policy.choose_views(track_observations, width=width, height=height):
            bounds = zero_shot_policy.crop_bounds((left * width, top * height, right * width, bottom * height), width, height)
            crops[frame_index].append((wanted_tracks[source_track_id], bounds))
    return dict(crops)


def embed_labelled_views(dataset_directory: Path, labels_path: Path, scorer: Any, root: Path, taxonomy: dict[str, Any]) -> LabelledViews:
    """Decode the chosen views of every labelled track of one dataset and embed them with the frozen model."""
    from PIL import Image

    manifest = contract.load_manifest(dataset_directory)
    classes = training_classes(contract.load_labels(labels_path, manifest, taxonomy))
    crops = chosen_crops(extraction.read_observations(dataset_directory), manifest, set(classes))
    track_ids, batches, pending = [], [], []

    def flush() -> None:
        if pending:
            with scorer.torch.inference_mode():
                batches.append(scorer.image_embeddings(scorer.pixels(pending)).float().cpu().numpy())
            for image in pending:
                image.close()
            pending.clear()

    for frame_index, _, pixels in extraction.decoded_frames(Path(root) / manifest['source']['file'], 'rgb24', crops):
        with Image.fromarray(pixels) as image:
            for track_id, bounds in crops[frame_index]:
                track_ids.append(track_id)
                pending.append(image.crop(bounds))
                if len(pending) == EMBEDDING_BATCH_CROPS:
                    flush()
    flush()
    _require(len(track_ids) > 0, f'{manifest["dataset_id"]} has no labelled track with a view')
    class_codes = [classes[track_id] for track_id in track_ids]
    tracks_per_class = Counter(classes[track_id] for track_id in set(track_ids))
    source = manifest['source']
    return LabelledViews(
        dataset_id=manifest['dataset_id'], embeddings=numpy.concatenate(batches), track_ids=track_ids, class_codes=class_codes,
        provenance={'dataset_id': manifest['dataset_id'], 'source_sha256': source['sha256'], 'source_license': source['license'],
                    'source_attribution': source['attribution'], 'labels': Path(labels_path).name,
                    'labels_sha256': file_sha256(Path(labels_path)), 'views': len(track_ids),
                    'tracks_per_class': dict(sorted(tracks_per_class.items()))})


def fit_head(embeddings: numpy.ndarray, class_codes: Sequence[str], *, inverse_regularisation: float) -> tuple[list[str], numpy.ndarray, numpy.ndarray]:
    """Fit the logistic regression and return its classes with one float32 weight row and one bias per class."""
    from sklearn.linear_model import LogisticRegression

    _require(embeddings.ndim == 2 and embeddings.shape[0] == len(class_codes), 'Every view needs one embedding and one class')
    _require(len(set(class_codes)) >= 3, 'The head needs views of at least three classes')
    _require(bool(numpy.isfinite(embeddings).all()), 'An embedding is not finite')
    model = LogisticRegression(C=inverse_regularisation, max_iter=MAX_ITERATIONS).fit(embeddings, list(class_codes))
    _require(int(model.n_iter_[0]) < MAX_ITERATIONS, 'The logistic regression did not converge')
    return list(model.classes_), model.coef_.astype(numpy.float32), model.intercept_.astype(numpy.float32)


def write_head(description_path: Path, *, version: str, taxonomy: dict[str, Any], classes: Sequence[str], weights: numpy.ndarray,
               bias: numpy.ndarray, zero_shot_weight: float, training: dict[str, Any]) -> dict[str, Any]:
    """Write the weights and the description that pins them as two new files, and return the head as it loads."""
    from safetensors.numpy import save_file

    description_path = Path(description_path)
    _require(description_path.suffix == '.json', 'The head description must be a .json file')
    weights_path = description_path.with_suffix('.safetensors')
    _require(not description_path.exists() and not weights_path.exists(), 'A head with this name already exists')
    _require(weights.dtype == bias.dtype == numpy.float32 and weights.shape[0] == bias.shape[0] == len(classes),
             'The head needs one float32 weight row and one bias per class')
    save_file(dict(zip(zero_shot_head.WEIGHT_TENSORS, (weights, bias), strict=True)), str(weights_path))
    document = {'schema_version': zero_shot_head.HEAD_SCHEMA_VERSION, 'version': version, 'taxonomy_version': taxonomy['version'],
                'checkpoint': zero_shot_head.checkpoint_binding(SIGLIP2), 'embedding': zero_shot_head.embedding_kind(SIGLIP2),
                'method': zero_shot_head.METHOD, 'classes': list(classes), 'weights_file': weights_path.name,
                'weights_sha256': file_sha256(weights_path), 'zero_shot_weight': zero_shot_weight, 'training': training}
    partial = description_path.with_name(description_path.name + '.partial')
    partial.write_text(json.dumps(document, indent=1, allow_nan=False) + '\n', encoding='utf-8')
    os.replace(partial, description_path)
    return zero_shot_head.load_head(description_path, taxonomy, SIGLIP2)
