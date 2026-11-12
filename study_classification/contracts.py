"""Bounded metadata-only P4 wire contract. No framework or model imports."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
import re
from uuid import UUID, uuid4, uuid5

from . import CLASS_ORDER

MAX_ASSESSMENT_BYTES = 32 * 1024
GENERIC_LABELS = frozenset({'person', 'bicycle', 'car', 'motorcycle', 'bus', 'truck'})
ELIGIBLE_LABELS = frozenset({'car', 'motorcycle', 'bus', 'truck'})
STATUSES = frozenset({'pending', 'classified', 'unknown', 'review_required', 'not_applicable', 'error'})
HASH_FIELDS = ('detector_sha256', 'tracker_sha256', 'classifier_sha256', 'taxonomy_sha256',
               'preprocessing_sha256', 'calibration_sha256')


def bounded_slug(value, maximum=128):
    if not isinstance(value, str) or not re.fullmatch(r'[a-z0-9][a-z0-9._-]{0,' + str(maximum-1) + '}', value) or '..' in value:
        raise ValueError('Expected bounded lowercase version/reason identifier')
    return value


def canonical_uuid(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError('Expected a canonical UUID string')
    return value


def sha256_hex(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-f0-9]{64}', value):
        raise ValueError('Expected lowercase SHA-256')
    return value


def utc_time(value):
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError('Expected bounded UTC source timestamp')
    stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if stamp.tzinfo is None or stamp.utcoffset().total_seconds() != 0:
        raise ValueError('Source and processing timestamps must be UTC')
    return stamp


def integer(value, *, minimum=0):
    if type(value) is not int or not minimum <= value <= 2**53-1:
        raise ValueError('Expected bounded integer identity/revision')
    return value


def validate_probabilities(values):
    if not isinstance(values, (list, tuple)) or len(values) != 4 or any(
            type(value) not in {int, float} or not math.isfinite(value) or not 0 <= value <= 1 for value in values):
        raise ValueError('Expected four finite normalized probabilities')
    if not math.isclose(sum(values), 1.0, abs_tol=1e-5, rel_tol=0):
        raise ValueError('Probability vector is not normalized')
    return list(values)


def validate_provenance(value):
    if not isinstance(value, dict) or set(value) != set(HASH_FIELDS) | {'engine', 'device', 'precision'}:
        raise ValueError('Composite runtime provenance fields do not match')
    for key in HASH_FIELDS:
        sha256_hex(value[key])
    if (value['engine'], value['device'], value['precision']) != ('openvino', 'CPU', 'float32'):
        raise ValueError('Study classifier requires OpenVINO CPU FP32')
    return dict(value)


@dataclass(frozen=True)
class JobToken:
    camera_id: str
    session_id: str
    source_track_id: int
    source_frame_id: int
    source_occurred_at: str
    bundle_id: str
    classifier_model_version: str
    taxonomy_version: str
    preprocessing_sha256: str
    observed_label: str
    job_id: str = field(default_factory=lambda: str(uuid4()))

    def __post_init__(self):
        for value in (self.camera_id, self.session_id, self.bundle_id, self.job_id):
            canonical_uuid(value)
        integer(self.source_track_id, minimum=1)
        integer(self.source_frame_id)
        utc_time(self.source_occurred_at)
        bounded_slug(self.classifier_model_version)
        bounded_slug(self.taxonomy_version)
        sha256_hex(self.preprocessing_sha256)
        if self.observed_label not in GENERIC_LABELS:
            raise ValueError('Observed label must remain one of the six generic classes')

    @property
    def track_key(self):
        return self.camera_id, self.session_id, self.source_track_id


def make_assessment(token: JobToken, *, revision: int, status: str, reason: str,
                    probabilities=None, evidence=(), inference_ms=None,
                    completed_at=None, provenance=None):
    if not isinstance(token, JobToken):
        raise ValueError('Assessment requires a validated job identity')
    integer(revision, minimum=1)
    if status not in STATUSES:
        raise ValueError('Unknown study assessment state')
    bounded_slug(reason)
    probability = None if probabilities is None else validate_probabilities(probabilities)
    confidence = max(probability) if probability is not None else None
    selected = CLASS_ORDER[probability.index(confidence)] if probability is not None and status == 'classified' else None
    if status == 'classified' and probability is None:
        raise ValueError('Classified assessment requires valid probabilities')
    completed_at = completed_at or datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
    payload = {'type': 'assessment', 'schema_version': 1,
        'event_id': str(uuid5(UUID(token.job_id), str(revision))),
        'camera_id': token.camera_id, 'session_id': token.session_id,
        'source_track_id': token.source_track_id, 'source_frame_id': token.source_frame_id,
        'source_occurred_at': token.source_occurred_at, 'occurred_at': token.source_occurred_at,
        'job_id': token.job_id, 'bundle_id': token.bundle_id,
        'classifier_model_version': token.classifier_model_version,
        'taxonomy_version': token.taxonomy_version, 'preprocessing_sha256': token.preprocessing_sha256,
        'observed_label': token.observed_label, 'assessment_revision': revision,
        'assessment_status': status, 'study_class': selected, 'class_order': list(CLASS_ORDER),
        'probabilities': probability, 'confidence': confidence, 'reason': reason,
        'evidence_count': len(evidence), 'evidence': [dict(item) for item in evidence],
        'completed_at': completed_at, 'inference_ms': inference_ms,
        'provenance': validate_provenance(provenance)}
    return validate_assessment(payload)


def validate_assessment(value, *, expected_camera=None, expected_session=None, expected_bundle=None):
    if not isinstance(value, dict):
        raise ValueError('Assessment must be a metadata object')
    expected = {'type', 'schema_version', 'event_id', 'camera_id', 'session_id', 'source_track_id',
        'source_frame_id', 'source_occurred_at', 'occurred_at', 'job_id', 'bundle_id',
        'classifier_model_version', 'taxonomy_version', 'preprocessing_sha256', 'observed_label',
        'assessment_revision', 'assessment_status', 'study_class', 'class_order', 'probabilities',
        'confidence', 'reason', 'evidence_count', 'evidence', 'completed_at', 'inference_ms', 'provenance'}
    if set(value) != expected or type(value['schema_version']) is not int or value['schema_version'] != 1 or value['type'] != 'assessment':
        raise ValueError('Assessment field/schema mismatch; image/path blobs are not accepted')
    token = JobToken(**{key: value[key] for key in JobToken.__dataclass_fields__})
    for key, wanted in (('camera_id', expected_camera), ('session_id', expected_session), ('bundle_id', expected_bundle)):
        if wanted is not None and value[key] != wanted:
            raise ValueError('Assessment identity belongs to another camera/session/bundle')
    integer(value['assessment_revision'], minimum=1)
    if value['event_id'] != str(uuid5(UUID(token.job_id), str(value['assessment_revision']))):
        raise ValueError('Assessment event id does not match job/revision')
    if value['assessment_status'] not in STATUSES or value['class_order'] != list(CLASS_ORDER):
        raise ValueError('Assessment state/class order invalid')
    probability = None if value['probabilities'] is None else validate_probabilities(value['probabilities'])
    top = max(probability) if probability else None
    if value['confidence'] is not None and (type(value['confidence']) not in {int,float} or not math.isfinite(value['confidence'])):
        raise ValueError('Confidence must be a finite numeric score, never boolean')
    selected = CLASS_ORDER[probability.index(top)] if probability and value['assessment_status'] == 'classified' else None
    if value['study_class'] != selected or value['confidence'] != top or (value['assessment_status'] == 'classified' and probability is None):
        raise ValueError('Only a classified assessment may carry the derived study class')
    if token.observed_label not in ELIGIBLE_LABELS and (selected is not None or value['assessment_status'] != 'not_applicable' or probability is not None):
        raise ValueError('Person/bicycle remain not applicable to study vehicle classes')
    if token.observed_label in ELIGIBLE_LABELS and value['assessment_status'] == 'not_applicable':
        raise ValueError('Eligible vehicles cannot be marked not applicable')
    bounded_slug(value['reason'])
    if value['occurred_at'] != value['source_occurred_at'] or utc_time(value['completed_at']) < utc_time(value['occurred_at']):
        raise ValueError('Assessment must preserve source event time and separate later completion time')
    if value['inference_ms'] is not None and (type(value['inference_ms']) not in {int,float} or not math.isfinite(value['inference_ms']) or not 0 <= value['inference_ms'] <= 3_600_000):
        raise ValueError('Inference duration must be a bounded nonnegative finite number')
    evidence = value['evidence']
    if not isinstance(evidence, list) or len(evidence) > 5 or type(value['evidence_count']) is not int or value['evidence_count'] != len(evidence):
        raise ValueError('Evidence references must be bounded to five metadata items')
    seen = set()
    for item in evidence:
        if not isinstance(item, dict) or set(item) != {'source_frame_id','source_occurred_at','quality_reason'}:
            raise ValueError('Evidence must contain source frame/time and bounded quality reason only')
        integer(item['source_frame_id'])
        utc_time(item['source_occurred_at'])
        bounded_slug(item['quality_reason'])
        key = item['source_frame_id'], item['source_occurred_at']
        if key in seen:
            raise ValueError('Duplicate evidence cannot inflate view count')
        seen.add(key)
    provenance = validate_provenance(value['provenance'])
    if provenance['preprocessing_sha256'] != value['preprocessing_sha256']:
        raise ValueError('Preprocessing hash differs from composite provenance')
    if len(json.dumps(value, separators=(',', ':'), allow_nan=False).encode('utf-8'))+1 > MAX_ASSESSMENT_BYTES:
        raise ValueError('Assessment exceeds the 32 KiB metadata limit')
    return json.loads(json.dumps(value, allow_nan=False))


def validate_study_status(value):
    allowed={'enabled','state','ready','reason','durable_handoff_ready','observations_skipped',
        'quality_rejected','bundle_id','release_ready','scheduler','error_type'}
    if not isinstance(value,dict) or set(value)-allowed or not {'enabled','state','ready','reason'}.issubset(value):
        raise ValueError('Unknown study health fields; metadata only')
    states={'disabled','ready','shadow','degraded','error','stopped','draining','blocked','awaiting_bundle'}
    if value['state'] not in states or type(value['enabled']) is not bool or type(value['ready']) is not bool:
        raise ValueError('Invalid classifier health state')
    bounded_slug(value['reason'])
    for key in ('durable_handoff_ready','release_ready'):
        if key in value and type(value[key]) is not bool:raise ValueError('Health flags must be boolean')
    for key in ('observations_skipped','quality_rejected'):
        if key in value:integer(value[key])
    if 'bundle_id' in value:canonical_uuid(value['bundle_id'])
    if 'error_type' in value and (not isinstance(value['error_type'],str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,63}',value['error_type'])):
        raise ValueError('Error type must be a bounded technical class name')
    scheduler=value.get('scheduler')
    if scheduler is not None:
        if not isinstance(scheduler,dict) or len(scheduler)>64:raise ValueError('Invalid scheduler counters')
        for key,item in scheduler.items():
            bounded_slug(key)
            if key in {'draining','worker_alive'}:
                if type(item) is not bool:raise ValueError('Invalid scheduler flag')
            elif key=='health':
                if item not in {'ready','error','stopped','draining'}:raise ValueError('Invalid scheduler health')
            else:integer(item)
    if len(json.dumps(value,allow_nan=False).encode())>16*1024:raise ValueError('Health envelope too large')
    return json.loads(json.dumps(value,allow_nan=False))
