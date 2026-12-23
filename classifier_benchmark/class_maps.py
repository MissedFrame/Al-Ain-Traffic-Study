"""Detector class maps: each raw model label becomes the capture classes it may stand for.

A label that spans several capture classes lists them all, and a label that is
not a counted motor vehicle lists none. Labels are compared the way production
compares UVH-26 labels, so `Two-wheeler` and `twowheeler` are the same label.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dataset_tools.capture_classes import PROJECT_ROOT, reporting_code
from dataset_tools.validation import strict_json_object
from study_classification.uvh26_matching import _label_key

SCHEMA_VERSION = 1
CLASS_MAP_DIRECTORY = PROJECT_ROOT / 'config/taxonomies/detector-class-maps'
IDENTITY = 'identity'
CAPTURE_LEVEL = 'capture'
_DOCUMENT_KEYS = frozenset({'schema_version', 'detector', 'capture_taxonomy', 'labels'})


@dataclass(frozen=True)
class ClassMap:
    detector: str
    capture_taxonomy: str
    candidates_by_label_key: dict[str, tuple[str, ...]]

    def candidates(self, label: str) -> tuple[str, ...]:
        """Return the capture classes a raw label may stand for; none means not a counted motor vehicle."""
        label_key = _label_key(label)
        _require(label_key in self.candidates_by_label_key, f'{self.detector} class map has no entry for label {label!r}')
        return self.candidates_by_label_key[label_key]

    def require_label_space(self, label_space: Iterable[str]) -> None:
        missing = sorted(label for label in label_space if _label_key(label) not in self.candidates_by_label_key)
        _require(not missing, f'{self.detector} class map does not cover: {", ".join(missing)}')


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def capture_codes(taxonomy: dict[str, Any]) -> list[str]:
    return [item['code'] for item in taxonomy['classes']]


def level_codes(taxonomy: dict[str, Any], level: str) -> dict[str, str]:
    """Return code -> display name for the capture classes or for one reporting scheme, in file order."""
    if level == CAPTURE_LEVEL:
        return {item['code']: item['name'] for item in taxonomy['classes']}
    _require(level in taxonomy['reporting_schemes'], f'Unknown scoring level {level!r}')
    return dict(taxonomy['reporting_schemes'][level]['codes'])


def resolve_candidates(taxonomy: dict[str, Any], *, level: str, candidates: Iterable[str]) -> str | None:
    """Return the one code every candidate agrees on at this level, or None when they do not settle it."""
    if level == CAPTURE_LEVEL:
        codes = set(candidates)
    else:
        codes = {reporting_code(taxonomy, scheme=level, capture_class=candidate) for candidate in candidates}
    return next(iter(codes)) if len(codes) == 1 else None


def validate_class_map(document: dict[str, Any], taxonomy: dict[str, Any]) -> ClassMap:
    _require(set(document) == _DOCUMENT_KEYS, f'A class map has exactly the keys {", ".join(sorted(_DOCUMENT_KEYS))}')
    _require(document['schema_version'] == SCHEMA_VERSION, 'Unsupported class map schema_version')
    detector = document['detector']
    _require(isinstance(detector, str) and detector.strip() != '', 'detector must name the model family')
    _require(document['capture_taxonomy'] == taxonomy['version'],
             f'{detector}: class map targets {document["capture_taxonomy"]!r}, not {taxonomy["version"]!r}')
    labels = document['labels']
    _require(isinstance(labels, dict) and len(labels) > 0, f'{detector}: labels must be a non-empty object')
    known_codes = set(capture_codes(taxonomy))
    candidates_by_label_key: dict[str, tuple[str, ...]] = {}
    for label, candidates in labels.items():
        label_key = _label_key(label)
        _require(label_key not in candidates_by_label_key, f'{detector}: label {label!r} repeats an earlier label')
        _require(isinstance(candidates, list) and all(isinstance(candidate, str) for candidate in candidates),
                 f'{detector}/{label}: candidates must be a list of capture class codes')
        _require(len(set(candidates)) == len(candidates), f'{detector}/{label}: a candidate is listed twice')
        unknown = sorted(set(candidates) - known_codes)
        _require(not unknown, f'{detector}/{label}: unknown capture class {", ".join(unknown)}')
        candidates_by_label_key[label_key] = tuple(candidates)
    return ClassMap(detector, document['capture_taxonomy'], candidates_by_label_key)


def load_class_map(path: Path, taxonomy: dict[str, Any]) -> ClassMap:
    return validate_class_map(strict_json_object(Path(path)), taxonomy)


def identity_class_map(taxonomy: dict[str, Any]) -> ClassMap:
    """Map every capture class code to itself, for runs that already answer in capture classes."""
    return ClassMap(IDENTITY, taxonomy['version'], {_label_key(code): (code,) for code in capture_codes(taxonomy)})


def class_map_from_argument(argument: str, taxonomy: dict[str, Any]) -> ClassMap:
    return identity_class_map(taxonomy) if argument == IDENTITY else load_class_map(Path(argument), taxonomy)
