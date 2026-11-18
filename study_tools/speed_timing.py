"""Pure, versioned observation timing alongside immutable speed evidence.

Declared anchors establish software timing only, never authenticated capture UTC.
Callers validate the original speed payload before deriving this projection.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from fractions import Fraction
import hashlib
import json
import re
from uuid import UUID

ANCHOR_SCHEMA_VERSION = 1
TIMING_SCHEMA_VERSION = 1
ANCHOR_VERSION = ANCHOR_SCHEMA_VERSION
TIMING_VERSION = TIMING_SCHEMA_VERSION
SELECTED_INSTANT = 'section_traversal_completion'
PRECISION = 'utc_microsecond_half_even'
MAPPING_METHOD = 'declared_offline_first_pts'
OBSERVATION_PROJECTION_FIELDS = ['observed_at', 'observation_timing', 'observation_timing_sha256']
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_ANCHOR_FIELDS = {'schema_version', 'epoch', 'anchor_pts', 'time_base_num',
                  'time_base_den', 'anchor_utc', 'origin_kind', 'mapping_method'}


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
        ensure_ascii=True, allow_nan=False).encode('utf-8')).hexdigest()


def _utc(value):
    if isinstance(value, str):
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})', value):
            raise ValueError('Invalid observation UTC precision')
        try: value = datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError: raise ValueError('Invalid observation UTC') from None
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError('Observation UTC must be aware')
    try: return value.astimezone(timezone.utc)
    except (ValueError, OverflowError): raise ValueError('Observation UTC out of range') from None


def _stamp(value):
    return _utc(value).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def _integer(value, low, high):
    if type(value) is not int or not low <= value < high:
        raise ValueError('Invalid observation clock integer')
    return value


def _base(num, den):
    result = Fraction(_integer(num, 1, 2**63), _integer(den, 1, 2**63))
    if (result.numerator, result.denominator) != (num, den):
        raise ValueError('Observation time base must be reduced')
    return result


def validate_observation_anchor(anchor, *, epoch=None, time_base=None, pts=None):
    """Return an owned canonical positive mapping; absence is handled by callers."""
    if type(anchor) is not dict or set(anchor) != _ANCHOR_FIELDS:
        raise ValueError('Invalid observation anchor fields')
    if type(anchor['schema_version']) is not int or anchor['schema_version'] != ANCHOR_SCHEMA_VERSION:
        raise ValueError('Unsupported observation anchor version')
    if not isinstance(anchor['epoch'], str) or not 1 <= len(anchor['epoch']) <= 256:
        raise ValueError('Invalid observation anchor epoch')
    if epoch is not None and anchor['epoch'] != epoch:
        raise ValueError('Observation anchor epoch mismatch')
    base = _base(anchor['time_base_num'], anchor['time_base_den'])
    anchor_pts = _integer(anchor['anchor_pts'], -(2**63), 2**63)
    if time_base is not None and base != time_base:
        raise ValueError('Observation anchor time base mismatch')
    if pts is not None and anchor_pts * base > pts * base:
        raise ValueError('Observation anchor follows source evidence')
    if anchor['origin_kind'] not in ('test', 'recorded') or anchor['mapping_method'] != MAPPING_METHOD:
        raise ValueError('Invalid observation mapping declaration')
    if not isinstance(anchor['anchor_utc'], str):
        raise ValueError('Observation anchor UTC must be JSON text')
    result = deepcopy(anchor)
    result['anchor_utc'] = _stamp(anchor['anchor_utc'])
    return result


def _rational(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 128:
        raise ValueError('Invalid observation rational instant')
    try: return Fraction(value)
    except (ValueError, ZeroDivisionError, OverflowError):
        raise ValueError('Invalid observation rational instant') from None


def _clock(clock, epoch, base):
    if not isinstance(clock, dict) or clock.get('epoch') != epoch:
        raise ValueError('Observation crossing epoch mismatch')
    pts = _integer(clock.get('pts'), -(2**63), 2**63)
    actual = _base(clock.get('time_base_num'), clock.get('time_base_den'))
    if actual != base or ('time_base' in clock and _rational(clock['time_base']) != base):
        raise ValueError('Observation crossing time base mismatch')
    return pts * base


def derive_observation_timing(measurement, observation_anchor):
    """Map the second interpolated crossing to canonical UTC, or return unknown."""
    if observation_anchor is None:
        return None
    try:
        epoch = measurement['source_epoch']
        anchor = validate_observation_anchor(observation_anchor, epoch=epoch)
        base = _base(anchor['time_base_num'], anchor['time_base_den'])
        for key in ('measurement_id', 'payload_sha256'):
            if not isinstance(measurement[key], str) or not re.fullmatch('[0-9a-f]{64}', measurement[key]):
                raise ValueError('Invalid timed measurement hash')
        for key in ('camera_id', 'session_id'):
            if str(UUID(measurement[key])) != measurement[key]:
                raise ValueError('Invalid timed measurement identity')
        crossings = measurement['crossings']
        if not isinstance(crossings, list) or len(crossings) != 2:
            raise ValueError('Invalid timed crossing pair')
        if [c['gate'] for c in crossings] != measurement['direction'].split('_to_'):
            raise ValueError('Invalid timed crossing direction')
        instants = []
        for crossing in crossings:
            before = _clock(crossing['before']['source_time'], epoch, base)
            after = _clock(crossing['after']['source_time'], epoch, base)
            instant = _rational(crossing['source_seconds_rational'])
            if not anchor['anchor_pts'] * base <= before < after or not before <= instant <= after:
                raise ValueError('Invalid observation crossing bracket')
            instants.append(instant)
        if not instants[0] < instants[1]:
            raise ValueError('Invalid observation crossing order')
        delta = _utc(anchor['anchor_utc']) - _EPOCH
        anchor_ticks = (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
        ticks = round(Fraction(anchor_ticks) + 1_000_000 * (instants[1] - anchor['anchor_pts'] * base))
        observed_at = _stamp(_EPOCH + timedelta(microseconds=ticks))
        timing = {'schema_version': TIMING_SCHEMA_VERSION,
            'measurement_id': measurement['measurement_id'], 'payload_sha256': measurement['payload_sha256'],
            'camera_id': measurement['camera_id'], 'session_id': measurement['session_id'],
            'source_epoch': epoch, 'observation_anchor': anchor, 'anchor_sha256': _digest(anchor),
            'selected_instant': SELECTED_INSTANT, 'selected_source_seconds_rational': str(instants[1]),
            'observed_at': observed_at, 'precision': PRECISION}
        return {'observed_at': observed_at, 'observation_timing': timing,
                'observation_timing_sha256': _digest(timing)}
    except (KeyError, TypeError, AttributeError, IndexError, OverflowError, ZeroDivisionError, RecursionError):
        raise ValueError('Malformed observation timing evidence') from None


def verify_observation_timing(measurement, observed_at, observation_timing, observation_timing_sha256):
    """Recompute all retained timing fields; never mutate or re-hash input JSON."""
    if observed_at is None and observation_timing is None and observation_timing_sha256 is None:
        return None
    if observed_at is None or type(observation_timing) is not dict or not isinstance(observation_timing_sha256, str):
        raise ValueError('Partial observation timing projection')
    try:
        if _digest(observation_timing) != observation_timing_sha256:
            raise ValueError('Retained observation timing hash mismatch')
    except (TypeError, OverflowError, RecursionError):
        raise ValueError('Malformed retained observation timing JSON') from None
    result = derive_observation_timing(measurement, observation_timing.get('observation_anchor'))
    if result is None or result['observed_at'] != _stamp(observed_at) or result['observation_timing'] != observation_timing or result['observation_timing_sha256'] != observation_timing_sha256:
        raise ValueError('Observation timing projection mismatch')
    return result
