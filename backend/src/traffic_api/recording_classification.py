"""Validate private exploratory classifications for an immutable motor cohort."""

import hashlib
import json
import os

from dataset_tools.capture_classes import NO_CAPTURE_CLASS
from dataset_tools.paths import safe_file
from traffic_api.recording_measurements import _file_identity, _handle_signature
from traffic_api.recording_report import MOTOR_LABELS, STUDY_CLASSES


PILOT_RECEIPT = 'automatic-classification-v1.json'
ADAPTIVE_PILOT_RECEIPT = 'automatic-classification-v2.json'
UVH26_PILOT_RECEIPT = 'automatic-classification-v3.json'
UVH26_QUERY_RECEIPT = 'automatic-classification-v4.json'
UVH26_REVISED_RECEIPT = 'automatic-classification-v5.json'
ZERO_SHOT_RECEIPT = 'automatic-classification-v6.json'
_RECEIPTS = (PILOT_RECEIPT, ADAPTIVE_PILOT_RECEIPT, UVH26_PILOT_RECEIPT, UVH26_QUERY_RECEIPT, UVH26_REVISED_RECEIPT,
             ZERO_SHOT_RECEIPT)
_ZERO_SHOT_VERSION = 6
_POLICY_VERSIONS = {'uvh26': 3, 'uvh26_query_aware': 4, 'uvh26_revised_matching': 5,
                    'siglip2_zero_shot': _ZERO_SHOT_VERSION, 'siglip2_trained_head': _ZERO_SHOT_VERSION}
_ROW_FIELDS = frozenset({'track_id', 'source_track_id', 'study_class', 'reason'})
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


def _zero_shot_provenance(payload, cohort, recording_policy):
    from study_classification.recording_zero_shot import RECORDING_RULES, zero_shot_model

    rule = RECORDING_RULES.get(recording_policy)
    if rule is None:
        raise ValueError('The recording was not sealed for a zero-shot classifier')
    model, processing = payload['model'], payload['processing']
    if (type(model) is not dict or model.get('device') not in ('cpu', 'cuda')
            or model != zero_shot_model(model['device'])):
        raise ValueError('Invalid zero-shot model provenance')
    expected_policy = rule.policy()
    if json.dumps(payload['policy'], sort_keys=True) != json.dumps(expected_policy, sort_keys=True):
        raise ValueError('Invalid zero-shot policy provenance')
    if (type(processing) is not dict or set(processing) != {'scored_views', 'model_load_ms', 'scoring_ms'}
            or any(type(value) is not int or not 0 <= value <= 2**31 - 1 for value in processing.values())
            or processing['scored_views'] > expected_policy['max_views_per_track'] * len(cohort)):
        raise ValueError('Invalid zero-shot processing evidence')
    return model['repository'], rule.reasons, expected_policy['class_map']


def _capture_class_agrees(row, class_map):
    capture_class, study_class = row['capture_class'], row['study_class']
    if capture_class is None:
        return True
    if type(capture_class) is not str or capture_class not in class_map:
        return False
    if study_class == 'UNKNOWN':
        return row['reason'] == 'unmapped_vehicle_type' and class_map[capture_class] is None
    return class_map[capture_class] == study_class


def _classification_counts(payload, run, facts, cohort, *, version):
    fields = {'schema_version', *_RUN_FIELDS, 'observed_facts_sha256', 'scope', 'model', 'rows'}
    if version >= 2:
        fields.update(('policy', 'evidence'))
    if version >= 4:
        fields.add('processing')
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
    if version >= 2:
        policy = payload['policy']
        evidence = payload['evidence']
        if type(evidence) is not dict or evidence != facts.get('classification_evidence'):
            raise ValueError('Classification evidence does not bind to the observed recording')
    row_fields, capture_class_map, capture_counts = _ROW_FIELDS, None, None
    if version == _ZERO_SHOT_VERSION:
        model_id, reasons, capture_class_map = _zero_shot_provenance(payload, cohort, run.get('recording_pilot_policy'))
        row_fields = _ROW_FIELDS | {'capture_class'}
        capture_counts = dict.fromkeys((*capture_class_map, NO_CAPTURE_CLASS), 0)
    elif version >= 3:
        from study_classification.recording_uvh26 import UVH26_MODEL, UVH26_REASONS, uvh26_policy, uvh26_review_flag

        if (type(model) is not dict or model.get('device') not in ('cpu', 'cuda')
                or model != {**UVH26_MODEL, 'device': model['device']}):
            raise ValueError('Invalid UVH-26 model provenance')
        if version >= 4:
            from study_classification.uvh26_shadow import query_aware_policy

            expected_policy = query_aware_policy(production=True, revised=version == 5)
            processing = payload['processing']
            if (type(processing) is not dict or set(processing) != {'first_frames', 'recovery_frames', 'recovery_tracks',
                    'model_load_ms', 'first_ms', 'recovery_ms'}
                    or any(type(value) is not int or not 0 <= value <= 2**31 - 1 for value in processing.values())
                    or processing['first_frames'] + processing['recovery_frames'] > facts['summary']['observed_frames']
                    or processing['recovery_frames'] > expected_policy['recovery_frame_limit']
                    or processing['recovery_tracks'] > len(cohort)
                    or processing['recovery_frames'] > expected_policy['recovery_views_per_track'] * processing['recovery_tracks']
                    or bool(processing['recovery_frames']) != bool(processing['recovery_tracks'])):
                raise ValueError('Invalid UVH-26 processing evidence')
        else:
            expected_policy = uvh26_policy()
        if json.dumps(policy, sort_keys=True) != json.dumps(expected_policy, sort_keys=True):
            raise ValueError('Invalid UVH-26 matching policy provenance')
        model_id = f"{model['model_id']}/{model['checkpoint']}"
        reasons = UVH26_REASONS
    else:
        if model != (_ADAPTIVE_MODEL if version == 2 else _PILOT_MODEL):
            raise ValueError('Invalid exploratory model provenance')
        if version == 2 and (policy != _ADAPTIVE_POLICY or type(policy['band_us']) is not int
                             or type(policy['max_crops_per_track']) is not int):
            raise ValueError('Invalid adaptive pilot policy provenance')
        model_id = model['model_id']
        reasons = _ADAPTIVE_REASONS if version == 2 else _LEGACY_REASONS
    rows = payload['rows']
    if type(rows) is not list or len(rows) != len(cohort):
        raise ValueError('Classification receipt does not cover the observed motor cohort')
    remaining = dict(cohort)
    counts = dict.fromkeys(_CLASSES, 0)
    for row in rows:
        if (type(row) is not dict or set(row) != row_fields
                or type(row['source_track_id']) is not int or type(row['track_id']) is not str
                or row['study_class'] not in _CLASSES
                or row['reason'] not in reasons[row['study_class']]
                or (capture_class_map is not None and not _capture_class_agrees(row, capture_class_map))):
            raise ValueError('Invalid classification row for the observed motor cohort')
        identity = remaining.pop(row['source_track_id'], None)
        if identity is None or identity[0] != row['track_id']:
            raise ValueError('Invalid classification row for the observed motor cohort')
        study_class, reason, observed_label = row['study_class'], row['reason'], identity[1]
        if 3 <= version < _ZERO_SHOT_VERSION and (uvh26_review_flag(observed_label, study_class)
                             or (reason == 'car_to_heavy_vehicle' and observed_label != 'car')):
            raise ValueError('UVH-26 classification violates the vehicle family guard')
        counts[study_class] += 1
        if capture_counts is not None:
            capture_counts[NO_CAPTURE_CLASS if row['capture_class'] is None else row['capture_class']] += 1
    result = {'state': 'exploratory', 'model_id': model_id, 'counts': counts,
              'observed_facts_sha256': facts['observed_facts_sha256']}
    if version >= 2:
        result['policy_id'] = policy['policy_id']
    if 4 <= version < _ZERO_SHOT_VERSION:
        result['processing'] = processing
    if capture_counts is not None:
        result['capture_counts'] = capture_counts
    return result


def classification_snapshot(directory, run, facts):
    """Return the verified pilot summary and its exact canonical receipt digest."""
    unavailable = ({'state': 'unavailable'}, None)
    count = facts['summary']['motor_vehicle_tracks']
    if not facts['scope']['whole'] or not 0 < count <= MAX_PILOT_TRACKS:
        return unavailable
    cohort = {row['source_track_id']: (row['track_id'], row['observed_label']) for row in facts['tracks']
              if row['observed_label'] in MOTOR_LABELS}
    if len(cohort) != count:
        return unavailable
    try:
        available = [(version, name) for version, name in enumerate(_RECEIPTS, start=1)
                     if os.path.lexists(directory / name)]
        if len(available) != 1:
            return unavailable
        version, filename = available[0]
        if (version if version >= 3 else None) != _POLICY_VERSIONS.get(run.get('recording_pilot_policy')):
            return unavailable
        payload, payload_sha = _read_pilot(directory, filename)
        return _classification_counts(payload, run, facts, cohort, version=version), payload_sha
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return unavailable


def automatic_classification(directory, run, facts):
    """Expose the verified classification summary."""
    return classification_snapshot(directory, run, facts)[0]
