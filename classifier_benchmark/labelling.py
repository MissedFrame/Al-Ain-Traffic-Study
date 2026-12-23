"""Build the blind labelling page: one HTML file beside a benchmark dataset's crops, for one labeller.

The page receives track identifiers, view geometry, crop paths and the capture
classes. Nothing else in the dataset directory is read, so no prediction can
reach the person labelling.
"""
from __future__ import annotations

from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any

from . import contract

TEMPLATE = Path(__file__).with_name('labelling_page.html')
LOGIC = Path(__file__).with_name('labelling_page.js')
PAYLOAD_PLACEHOLDER = '__LABELLING_PAYLOAD__'
LOGIC_PLACEHOLDER = '__LABELLING_LOGIC__'

CLASSIFIED_STATUS = 'reviewed'
NOT_APPLICABLE_STATUS = 'not_applicable'
UNRESOLVED_STATUS = 'unresolved'

DIGIT_KEYS = '1234567890'
# Classes past the ten digits: no letter that reads like a digit (o, l, i) and none of the fixed keys below.
EXTRA_CLASS_KEYS = 'xabcdfghjkmpqrstwy'
REASON_KEYS = 'abcdefghijklmnopqrstuvwxyz'
NOT_APPLICABLE_KEY = 'n'
UNRESOLVED_KEY = 'u'
UNDO_KEY = 'z'
EXPORT_KEY = 'e'
ALL_VIEWS_KEY = 'v'

_LABELLER = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}')


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def shuffled_track_ids(manifest: dict[str, Any]) -> list[str]:
    """Order tracks by a hash of dataset and track identifier, so any labelled prefix is a random sample."""
    dataset_id = manifest['dataset_id']
    return sorted((track['track_id'] for track in manifest['tracks']),
                  key=lambda track_id: hashlib.sha256(f'{dataset_id}\0{track_id}'.encode('utf-8')).digest())


def dataset_fingerprint(manifest: dict[str, Any]) -> str:
    """Identify the tracks and views, so progress saved for one build is never applied to a rebuilt dataset."""
    tracks = sorted([track['track_id'], [[view['view_id'], view['frame_index'], view['box'], view['crop']]
                                         for view in track['views']]] for track in manifest['tracks'])
    return hashlib.sha256(json.dumps(tracks, separators=(',', ':')).encode('utf-8')).hexdigest()[:16]


def _class_keys(class_codes: list[str]) -> dict[str, str]:
    available = DIGIT_KEYS + EXTRA_CLASS_KEYS
    _require(len(class_codes) <= len(available), 'The taxonomy has more capture classes than keys')
    return dict(zip(class_codes, available))


def _classes(taxonomy: dict[str, Any]) -> list[dict[str, Any]]:
    keys = _class_keys([item['code'] for item in taxonomy['classes']])
    heads = Counter(item['name'].partition(', ')[0] for item in taxonomy['classes'])
    classes = []
    for item in taxonomy['classes']:
        head, _, tail = item['name'].partition(', ')
        grouped = tail != '' and heads[head] > 1
        classes.append({'code': item['code'], 'name': item['name'], 'description': item['description'],
                        'examples': list(item.get('examples', [])), 'key': keys[item['code']],
                        'group': head if grouped else None, 'variant': tail if grouped else None})
    return classes


def _ambiguity_reasons(taxonomy: dict[str, Any]) -> list[dict[str, str]]:
    reasons = taxonomy['ambiguity_reasons']
    _require(len(reasons) <= len(REASON_KEYS), 'The taxonomy has more ambiguity reasons than keys')
    return [{'code': reason, 'name': reason.replace('_', ' ').capitalize(), 'key': key}
            for reason, key in zip(reasons, REASON_KEYS)]


def page_payload(manifest: dict[str, Any], taxonomy: dict[str, Any], labeller: str) -> dict[str, Any]:
    """Select what the page may know: tracks in labelling order, the taxonomy's classes and reasons, and the keys."""
    contract.validate_manifest(manifest)
    _require(isinstance(labeller, str) and _LABELLER.fullmatch(labeller) is not None,
             f'labeller is not a valid identifier: {labeller!r}')
    unclassified_statuses = {NOT_APPLICABLE_STATUS, UNRESOLVED_STATUS}
    _require(CLASSIFIED_STATUS in contract.CLASSIFIED_STATUSES and unclassified_statuses <= contract.UNCLASSIFIED_STATUSES
             and unclassified_statuses | {CLASSIFIED_STATUS} <= set(taxonomy['human_label_statuses']),
             'The taxonomy and the label contract must both accept every status the page writes')
    classes = _classes(taxonomy)
    reasons = _ambiguity_reasons(taxonomy)
    views = contract.track_views(manifest)
    return {
        'dataset_id': manifest['dataset_id'],
        'dataset_fingerprint': dataset_fingerprint(manifest),
        'labeller': labeller,
        'export_name': f'{labeller}.csv',
        'taxonomy_version': taxonomy['version'],
        'source': {'attribution': manifest['source']['attribution'], 'license': manifest['source']['license']},
        'frame_rate': manifest['source']['frame_rate'],
        'columns': list(contract.LABEL_COLUMNS),
        'statuses': {'classified': CLASSIFIED_STATUS, 'not_applicable': NOT_APPLICABLE_STATUS, 'unresolved': UNRESOLVED_STATUS},
        'classified_statuses': sorted(contract.CLASSIFIED_STATUSES),
        'unclassified_statuses': sorted(contract.UNCLASSIFIED_STATUSES),
        'classes': classes,
        'ambiguity_reasons': reasons,
        'bindings': {
            'class_keys': {item['key']: item['code'] for item in classes},
            'reason_keys': {reason['key']: reason['code'] for reason in reasons},
            'not_applicable_key': NOT_APPLICABLE_KEY, 'unresolved_key': UNRESOLVED_KEY, 'undo_key': UNDO_KEY,
            'export_key': EXPORT_KEY, 'all_views_key': ALL_VIEWS_KEY,
        },
        'tracks': [{'track_id': track_id, 'views': [
            {'view_id': view_id, 'crop': view['crop'], 'frame_index': view['frame_index'],
             'width': round(view['box'][2] - view['box'][0]), 'height': round(view['box'][3] - view['box'][1])}
            for view_id, view in views[track_id].items()]} for track_id in shuffled_track_ids(manifest)],
    }


def render_page(payload: dict[str, Any]) -> str:
    # Escaping every "<" keeps dataset and taxonomy text from closing the script element that carries it.
    encoded = json.dumps(payload, allow_nan=False, separators=(',', ':')).replace('<', r'\u003c')
    template = TEMPLATE.read_text(encoding='utf-8')
    _require(template.count(LOGIC_PLACEHOLDER) == 1 and template.count(PAYLOAD_PLACEHOLDER) == 1,
             'The page template must hold each placeholder exactly once')
    return template.replace(LOGIC_PLACEHOLDER, LOGIC.read_text(encoding='utf-8')).replace(PAYLOAD_PLACEHOLDER, encoded)


def build_page(dataset_directory: Path, labeller: str, taxonomy: dict[str, Any]) -> Path:
    """Write labelling-<labeller>.html into the dataset directory, replacing an earlier build."""
    dataset_directory = Path(dataset_directory)
    manifest = contract.load_manifest(dataset_directory)
    payload = page_payload(manifest, taxonomy, labeller)
    missing = sorted(view['crop'] for track in payload['tracks'] for view in track['views']
                     if not (dataset_directory / view['crop']).is_file())
    _require(len(missing) == 0,
             f'{dataset_directory} lacks {len(missing)} of the crop files its manifest lists, for example {", ".join(missing[:3])}')
    page = dataset_directory / f'labelling-{labeller}.html'
    partial = page.with_name(page.name + '.partial')
    partial.write_text(render_page(payload), encoding='utf-8')
    os.replace(partial, page)
    return page
