"""File contract shared by every benchmark tool: one manifest, many prediction runs, many label sheets.

A benchmark dataset is a directory:

    manifest.json                 tracks, and the views (frame and box) chosen for each
    crops/<track_id>/<view_id>.jpg
    predictions/<run_id>.json     one classifier's raw labels per view, before any class mapping
    labels/<labeller>.csv         one human label per track, in capture classes

Predictions keep the model's own label space so that class maps and voting
policies can be compared afterwards on the same stored run.
"""
from __future__ import annotations

import csv
import json
import os
import re
from pathlib import Path, PurePosixPath
from typing import Any

from dataset_tools.validation import strict_json_object

SCHEMA_VERSION = 1
MANIFEST_NAME = 'manifest.json'
PREDICTIONS_DIRECTORY = 'predictions'
LABELS_DIRECTORY = 'labels'
LABEL_COLUMNS = ('track_id', 'capture_class', 'status', 'ambiguity_reason', 'note')
# One run stores a score per label for every view, which passes the default 8 MiB bound on a five-minute clip.
MAX_BENCHMARK_JSON_BYTES = 256 * 1024 * 1024
CLASSIFIED_STATUSES = frozenset({'reviewed', 'adjudicated'})
UNCLASSIFIED_STATUSES = frozenset({'unresolved', 'not_applicable'})

_IDENTIFIER = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}')


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _identifier(value: Any, name: str) -> str:
    _require(isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None, f'{name} is not a valid identifier: {value!r}')
    return value


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _relative_path(value: Any, name: str) -> str:
    _require(isinstance(value, str) and value != '' and '\\' not in value, f'{name} must be a relative POSIX path')
    path = PurePosixPath(value)
    _require(not path.is_absolute() and '..' not in path.parts, f'{name} must stay inside the dataset directory')
    return value


def validate_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    _require(manifest.get('schema_version') == SCHEMA_VERSION, 'Unsupported manifest schema_version')
    _identifier(manifest.get('dataset_id'), 'dataset_id')
    source = manifest.get('source')
    _require(isinstance(source, dict), 'source must be an object')
    for key in ('file', 'sha256', 'license', 'attribution'):
        _require(isinstance(source.get(key), str) and source[key] != '', f'source.{key} is required')
    for key in ('frame_rate', 'width', 'height'):
        _require(_number(source.get(key)) and source[key] > 0, f'source.{key} must be positive')
    _require(isinstance(manifest.get('tracker'), dict), 'tracker provenance must be an object')
    tracks = manifest.get('tracks')
    _require(isinstance(tracks, list) and len(tracks) > 0, 'tracks must be a non-empty list')
    track_ids = set()
    for track in tracks:
        track_id = _identifier(track.get('track_id'), 'track_id')
        _require(track_id not in track_ids, f'Duplicate track_id {track_id}')
        track_ids.add(track_id)
        views = track.get('views')
        _require(isinstance(views, list) and len(views) > 0, f'{track_id}: views must be a non-empty list')
        view_ids = set()
        for view in views:
            view_id = _identifier(view.get('view_id'), f'{track_id} view_id')
            _require(view_id not in view_ids, f'{track_id}: duplicate view_id {view_id}')
            view_ids.add(view_id)
            frame_index = view.get('frame_index')
            _require(isinstance(frame_index, int) and not isinstance(frame_index, bool) and frame_index >= 0,
                     f'{track_id}/{view_id}: frame_index must be a non-negative integer')
            box = view.get('box')
            _require(isinstance(box, list) and len(box) == 4 and all(_number(edge) for edge in box)
                     and 0 <= box[0] < box[2] and 0 <= box[1] < box[3],
                     f'{track_id}/{view_id}: box must be [left, top, right, bottom] in source pixels')
            _relative_path(view.get('crop'), f'{track_id}/{view_id} crop')
    return manifest


def track_views(manifest: dict[str, Any]) -> dict[str, dict[str, dict[str, Any]]]:
    """Index a validated manifest as track_id -> view_id -> view."""
    return {track['track_id']: {view['view_id']: view for view in track['views']} for track in manifest['tracks']}


def validate_predictions(predictions: dict[str, Any], manifest: dict[str, Any]) -> dict[str, Any]:
    _require(predictions.get('schema_version') == SCHEMA_VERSION, 'Unsupported predictions schema_version')
    _require(predictions.get('dataset_id') == manifest['dataset_id'], 'Predictions belong to a different dataset')
    _identifier(predictions.get('run_id'), 'run_id')
    _require(isinstance(predictions.get('model'), dict), 'model provenance must be an object')
    label_space = predictions.get('label_space')
    _require(isinstance(label_space, list) and len(label_space) > 0 and all(isinstance(label, str) for label in label_space)
             and len(set(label_space)) == len(label_space), 'label_space must be a list of distinct labels')
    known_views = track_views(manifest)
    tracks = predictions.get('tracks')
    _require(isinstance(tracks, dict), 'tracks must map track_id to view predictions')
    for track_id, entries in tracks.items():
        _require(track_id in known_views, f'Prediction for unknown track {track_id}')
        _require(isinstance(entries, list), f'{track_id}: predictions must be a list')
        seen_views = set()
        for entry in entries:
            view_id = entry.get('view_id')
            _require(view_id in known_views[track_id], f'{track_id}: prediction for unknown view {view_id!r}')
            _require(view_id not in seen_views, f'{track_id}: more than one prediction for view {view_id}')
            seen_views.add(view_id)
            _require(entry.get('label') in label_space, f'{track_id}/{view_id}: label is outside label_space')
            _require(_number(entry.get('score')) and 0 <= entry['score'] <= 1, f'{track_id}/{view_id}: score must be within 0..1')
            scores = entry.get('scores')
            if scores is not None:
                _require(isinstance(scores, dict) and set(scores) <= set(label_space)
                         and all(_number(value) and 0 <= value <= 1 for value in scores.values()),
                         f'{track_id}/{view_id}: scores must map labels to values within 0..1')
    return predictions


def load_manifest(dataset_directory: Path) -> dict[str, Any]:
    return validate_manifest(strict_json_object(Path(dataset_directory) / MANIFEST_NAME, maximum_bytes=MAX_BENCHMARK_JSON_BYTES))


def load_predictions(path: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    return validate_predictions(strict_json_object(Path(path), maximum_bytes=MAX_BENCHMARK_JSON_BYTES), manifest)


def _write_json(path: Path, document: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + '.partial')
    partial.write_text(json.dumps(document, indent=1, allow_nan=False) + '\n', encoding='utf-8')
    os.replace(partial, path)
    return path


def write_manifest(dataset_directory: Path, manifest: dict[str, Any]) -> Path:
    return _write_json(Path(dataset_directory) / MANIFEST_NAME, validate_manifest(manifest))


def write_predictions(dataset_directory: Path, predictions: dict[str, Any], manifest: dict[str, Any]) -> Path:
    validate_predictions(predictions, manifest)
    return _write_json(Path(dataset_directory) / PREDICTIONS_DIRECTORY / f"{predictions['run_id']}.json", predictions)


def load_labels(path: Path, manifest: dict[str, Any], taxonomy: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Read one labeller's sheet as track_id -> row; a class is present only on classified rows."""
    capture_classes = {item['code'] for item in taxonomy['classes']}
    ambiguity_reasons = set(taxonomy['ambiguity_reasons'])
    known_tracks = set(track_views(manifest))
    labels: dict[str, dict[str, str]] = {}
    with Path(path).open(newline='', encoding='utf-8') as stream:
        reader = csv.DictReader(stream)
        _require(tuple(reader.fieldnames or ()) == LABEL_COLUMNS, f'Label columns must be {", ".join(LABEL_COLUMNS)}')
        for row in reader:
            track_id = row['track_id']
            _require(track_id in known_tracks, f'Label for unknown track {track_id!r}')
            _require(track_id not in labels, f'More than one label for track {track_id}')
            if row['status'] in CLASSIFIED_STATUSES:
                _require(row['capture_class'] in capture_classes, f'{track_id}: unknown capture class {row["capture_class"]!r}')
                _require(row['ambiguity_reason'] == '', f'{track_id}: a classified track carries no ambiguity reason')
            else:
                _require(row['status'] in UNCLASSIFIED_STATUSES, f'{track_id}: unknown status {row["status"]!r}')
                _require(row['capture_class'] == '', f'{track_id}: an unclassified track carries no capture class')
                _require(row['status'] != 'unresolved' or row['ambiguity_reason'] in ambiguity_reasons,
                         f'{track_id}: an unresolved track needs a listed ambiguity reason')
            labels[track_id] = row
    return labels
