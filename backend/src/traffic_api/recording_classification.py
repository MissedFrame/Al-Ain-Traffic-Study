"""Validate private exploratory classifications for an immutable motor cohort."""

import hashlib
import json
import os

from dataset_tools.paths import safe_file
from traffic_api.recording_measurements import _file_identity, _handle_signature
from traffic_api.recording_report import MOTOR_LABELS, STUDY_CLASSES


PILOT_RECEIPT = 'automatic-classification-v1.json'
ADAPTIVE_PILOT_RECEIPT = 'automatic-classification-v2.json'
MAX_PILOT_TRACKS = 4096
MAX_PILOT_BYTES = 1024 * 1024
_CLASSES = (*STUDY_CLASSES, 'UNKNOWN')
_PILOT_MODEL = {'model_id': 'wkcn/TinyCLIP-ViT-8M-16-Text-3M-YFCC15M',
                'weights_sha256': '9339ee3d736344d0ddcaa6c03edc9f89688f08caaea5401220885233da726fcc'}
_ADAPTIVE_MODEL = {**_PILOT_MODEL, 'revision': 'a2a8c6eaa2549ad66eb7c31b85022bf58273a26c'}
_ADAPTIVE_POLICY = {
    'policy_id': 'quality_and_temporal_vehicle_crops_v1',
    'specialist_policy_id': 'tinyclip_vehicle_specialists_v1',
    'selector_sha256': '12b06daea0fdc911fe83bdf32a3c6a747bc29e9988e9d236b237e0b0d79f8314',
    'specialist_sha256': 'ec5baf4fcb04b631b9974faa868a974f9b9123c9ab0a0cba9447afa6f6d87d94',
    'visual_pilot_sha256': '4cb58eb6b4f4611eebe9a401d77d4b233f2613ccea34db23efc699e98e8fa22b',
    'band_us': 200_000,
    'max_crops_per_track': 96,
}
_LEGACY_REASONS = {
    **dict.fromkeys(STUDY_CLASSES, ('consistent_subtype',)),
    'UNKNOWN': ('insufficient_views', 'ambiguous_or_out_of_scope', 'inconsistent_subtype',
                'low_score_or_margin', 'not_evaluated'),
}
_ADAPTIVE_ACCEPTED_REASONS = ('consistent_subtype', 'consistent_balanced_study_scores')
_ADAPTIVE_REASONS = {
    **dict.fromkeys(STUDY_CLASSES, _ADAPTIVE_ACCEPTED_REASONS),
    'MV': (*_ADAPTIVE_ACCEPTED_REASONS, 'consistent_enclosed_van_body'),
    'MC': (*_ADAPTIVE_ACCEPTED_REASONS, 'persistent_motorcycle_with_visual_support'),
    'UNKNOWN': ('conflicting_coherent_views', 'insufficient_coherent_evidence'),
}
_RUN_FIELDS = ('run_id', 'session_id', 'input_sha256', 'run_manifest_sha256', 'final_status_sha256')


def _unique_keys(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError('Duplicate key in classification receipt')
        value[key] = item
    return value


def _read_pilot(directory, filename):
    path = safe_file(directory, filename)
    signature = _file_identity(path)
    with path.open('rb') as stream:
        handle = _handle_signature(stream, signature)
        data = stream.read(MAX_PILOT_BYTES + 1)
        if _handle_signature(stream, signature) != handle:
            raise ValueError('Classification receipt changed during read')
    if len(data) != signature[2] or len(data) > MAX_PILOT_BYTES or _file_identity(path) != signature:
        raise ValueError('Invalid classification receipt file')
    receipt = json.loads(data, object_pairs_hook=_unique_keys)
    if type(receipt) is not dict or set(receipt) != {'payload', 'payload_sha256'}:
        raise ValueError('Invalid classification receipt envelope')
    payload = receipt['payload']
    canonical = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=True,
                           allow_nan=False).encode('ascii')
    payload_sha = hashlib.sha256(canonical).hexdigest()
    if receipt['payload_sha256'] != payload_sha:
        raise ValueError('Classification receipt integrity mismatch')
    return payload, payload_sha


def _classification_counts(payload, run, facts, cohort, *, adaptive):
    fields = {'schema_version', *_RUN_FIELDS, 'observed_facts_sha256', 'scope', 'model', 'rows'}
    if adaptive:
        fields.update(('policy', 'evidence'))
    version = 2 if adaptive else 1
    if (type(payload) is not dict or set(payload) != fields
            or type(payload['schema_version']) is not int or payload['schema_version'] != version
            or any(payload[key] != run[key] for key in _RUN_FIELDS)
            or payload['observed_facts_sha256'] != facts['observed_facts_sha256']):
        raise ValueError('Classification receipt does not bind to the observed recording')
    scope = payload['scope']
    if (type(scope) is not dict or set(scope) != {'start_us', 'end_us'}
            or any(type(value) is not int or value != facts['scope'][key] for key, value in scope.items())):
        raise ValueError('Classification receipt does not bind to the observed range')
    model = payload['model']
    if model != (_ADAPTIVE_MODEL if adaptive else _PILOT_MODEL):
        raise ValueError('Invalid exploratory model provenance')
    if adaptive:
        policy = payload['policy']
        if (policy != _ADAPTIVE_POLICY or type(policy['band_us']) is not int
                or type(policy['max_crops_per_track']) is not int):
            raise ValueError('Invalid adaptive pilot policy provenance')
        evidence = payload['evidence']
        if type(evidence) is not dict or evidence != facts.get('classification_evidence'):
            raise ValueError('Adaptive pilot evidence does not bind to the observed recording')
    reasons = _ADAPTIVE_REASONS if adaptive else _LEGACY_REASONS
    rows = payload['rows']
    if type(rows) is not list or len(rows) != len(cohort):
        raise ValueError('Classification receipt does not cover the observed motor cohort')
    remaining = dict(cohort)
    counts = dict.fromkeys(_CLASSES, 0)
    for row in rows:
        if (type(row) is not dict or set(row) != {'track_id', 'source_track_id', 'study_class', 'reason'}
                or type(row['source_track_id']) is not int or type(row['track_id']) is not str
                or remaining.pop(row['source_track_id'], None) != row['track_id']
                or row['study_class'] not in _CLASSES
                or row['reason'] not in reasons[row['study_class']]):
            raise ValueError('Invalid classification row for the observed motor cohort')
        counts[row['study_class']] += 1
    result = {'state': 'exploratory', 'model_id': model['model_id'], 'counts': counts,
              'observed_facts_sha256': facts['observed_facts_sha256']}
    if adaptive:
        result['policy_id'] = policy['policy_id']
    return result


def classification_snapshot(directory, run, facts):
    """Return the verified pilot summary and its exact canonical receipt digest."""
    unavailable = ({'state': 'unavailable'}, None)
    count = facts['summary']['motor_vehicle_tracks']
    if not facts['scope']['whole'] or not 0 < count <= MAX_PILOT_TRACKS:
        return unavailable
    cohort = {row['source_track_id']: row['track_id'] for row in facts['tracks']
              if row['observed_label'] in MOTOR_LABELS}
    if len(cohort) != count:
        return unavailable
    try:
        adaptive = os.path.lexists(directory / ADAPTIVE_PILOT_RECEIPT)
        if adaptive and os.path.lexists(directory / PILOT_RECEIPT):
            raise ValueError('Conflicting recording pilot receipts')
        payload, payload_sha = _read_pilot(directory, ADAPTIVE_PILOT_RECEIPT if adaptive else PILOT_RECEIPT)
        return _classification_counts(payload, run, facts, cohort, adaptive=adaptive), payload_sha
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return unavailable


def automatic_classification(directory, run, facts):
    """Expose the verified classification summary."""
    return classification_snapshot(directory, run, facts)[0]
