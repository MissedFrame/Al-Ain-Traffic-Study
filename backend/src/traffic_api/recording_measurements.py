"""Reconcile a closed recording's retained observations and replay configured geometry.

The legacy worker log predates a durable per-observation digest. Reconciliation
binds the observed bytes to the terminal run and PostgreSQL track projection. It
does not make the scene geometry or detector identities field-validated.
"""
from __future__ import annotations

from collections import Counter
from traffic_api.recording_storage import read_worker, worker_path
from datetime import datetime, timedelta, timezone
from fractions import Fraction
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
from tempfile import TemporaryDirectory
from uuid import UUID

from study_tools.speed_tracker import SpeedTracker
from traffic_api import passage_engine, turning_engine


_VERSION = 1
_SECOND_US = 1_000_000
_QUARTER_US = 900 * _SECOND_US
_GAP_SECONDS = .5
_GAP_US = int(_GAP_SECONDS * _SECOND_US)
_MAX_LINE = 2 * 1024 * 1024 + 2  # Existing worker protocol with Windows CRLF.
_MAX_TRACKS_PER_FRAME = 512
_MAX_SOURCE_TRACKS = 250_000  # Bound identity validation state for a recording.
_MAX_EVENTS = 200_000  # Bound event materialization before generating files.
_REPLAY_ORIGIN = datetime(2000, 1, 1, tzinfo=timezone.utc)
_LABELS = frozenset((*passage_engine.VEHICLE_LABELS, 'person', 'bicycle'))
_IDENTITY = ('run_id', 'session_id', 'camera_id', 'input_id', 'input_sha256',
             'model_id', 'model_sha256', 'config_sha256', 'origin', 'origin_kind')
_STATUS_FIELDS = (*_IDENTITY, 'source_epoch', 'first_pts', 'time_base_num', 'time_base_den',
                  'observed_start', 'observed_end', 'accepted_frames', 'rejected_frames',
                  'processed_frames', 'state', 'drain_state', 'retention')
_TRACK_PROOF = ('first_frame_id', 'first_seen_us', 'last_frame_id', 'last_seen_us',
                'observation_count', 'observed_label')
_EXECUTION_PROFILE = 'recording_execution_profile'
_CUDA_EXECUTION = {'runtime_backend': 'onnxruntime', 'requested_device': 'cuda',
                   'execution_provider': 'CUDAExecutionProvider', 'device': 'cuda:0', 'use_tf32': 0}


class RecordingEvidenceError(ValueError):
    """Retained observations are unsuitable for geometry replay."""


class RecordingMeasurementCancelled(InterruptedError):
    """The caller cancelled the replay before publication."""


def _require(condition, reason):
    if not condition:
        raise RecordingEvidenceError(reason)


def _text(value, *, limit=80):
    if (type(value) is not str or not 1 <= len(value.strip()) <= limit
            or any(ord(character) < 32 for character in value)):
        raise ValueError('Use a short, nonempty plain-text name or reference')
    return value.strip()


def _fields(value, expected, reason):
    if type(value) is not dict or value.keys() != expected:
        raise ValueError(reason)


def _gate_fields(value, positive='Positive side', negative='Negative side'):
    return {'algorithm': 'line_crossing_v1', 'anchor': 'bottom_center',
            'start': value['start'], 'end': value['end'], 'deadband': .005,
            'stable_observations': 2, 'max_gap_seconds': _GAP_SECONDS, 'timezone_name': 'UTC',
            'positive_label': positive, 'negative_label': negative,
            'eligible_labels': list(passage_engine.VEHICLE_LABELS),
            'repeat_policy': 'every_stable_crossing'}


def _turn_fields(value):
    # AM/PM policy is required by the shared engine's config but deliberately
    # unused here. Only elapsed movement measurements leave this adapter.
    return {'version': 1, 'algorithm': 'ordered_approaches_v1', 'anchor': 'bottom_center',
            'timezone_name': 'UTC', 'deadband': .005, 'stable_observations': 2,
            'max_gap_seconds': _GAP_SECONDS, 'max_traversal_seconds': 120.,
            'eligible_labels': list(passage_engine.VEHICLE_LABELS), 'repeat_policy': 'every_ordered_pair',
            'aggregation_time': 'entry', 'approaches': value['approaches'], 'routes': value['routes'],
            'peak_periods': {'am': {'start': '07:00', 'end': '09:00'},
                             'pm': {'start': '16:00', 'end': '19:00'}}, 'peak_step_minutes': 15}


def _speed_fields(value):
    return {'calibration_id': value['name'], 'version': 1,
            'gate_a': value['gate_a'], 'gate_b': value['gate_b'], 'distance_m': value['distance_m'],
            'max_gap_s': _GAP_SECONDS, 'max_traversal_s': 120.}


def validate_measurement_config(value):
    """Normalize independent optional passage, movement and speed geometry."""
    try:
        return _normalize_geometry(value)
    except (AttributeError, TypeError, OverflowError) as error:
        raise ValueError('Recording measurement geometry is malformed') from error


def _normalize_geometry(value):
    if type(value) is not dict or value.keys() - {'lines', 'turns', 'speeds'}:
        raise ValueError('Provide recording lines, turns, or speed sections')
    lines, turns, speeds = value.get('lines', []), value.get('turns'), value.get('speeds', [])
    if type(lines) is not list or len(lines) > passage_engine.MAX_LINES:
        raise ValueError('At most eight directional counting lines can be configured')
    if type(speeds) is not list or len(speeds) > 8:
        raise ValueError('At most eight speed sections can be configured')
    normalized_lines, normalized_speeds = [], []
    for line in lines:
        _fields(line, {'name', 'start', 'end', 'positive_label', 'negative_label'}, 'Invalid counting line fields')
        normalized = passage_engine.validate_config(_gate_fields(line, line['positive_label'], line['negative_label']))
        if normalized['positive_label'] == normalized['negative_label']:
            raise ValueError('The two counting directions need distinct labels')
        normalized_lines.append({'name': _text(line['name']), **{key: normalized[key]
            for key in ('start', 'end', 'positive_label', 'negative_label')}})
    if turns is not None:
        _fields(turns, {'approaches', 'routes'}, 'Provide approach gates and mapped turning routes')
        prepared = turning_engine.prepare(_turn_fields(turns))
        labels = [a['label'] for a in prepared.config['approaches']]
        if len(set(labels)) != len(labels):
            raise ValueError('Turning approach labels must be distinct')
        turns = {key: prepared.config[key] for key in ('approaches', 'routes')}
    for speed in speeds:
        _fields(speed, {'name', 'gate_a', 'gate_b', 'distance_m', 'reference'}, 'Invalid speed section fields')
        for gate in ('gate_a', 'gate_b'):
            _fields(speed[gate], {'start', 'end'}, 'Each speed gate needs two endpoints')
        if type(speed['distance_m']) not in (int, float) or not .01 <= speed['distance_m'] <= 10_000:
            raise ValueError('Enter a positive measured lane distance in metres')
        canonical = {**speed, 'name': _text(speed['name']), 'reference': _text(speed['reference'], limit=240)}
        validated = SpeedTracker(_speed_fields(canonical)).calibration
        for gate in ('gate_a', 'gate_b'):
            start, end = validated[gate]
            canonical[gate] = {'start': list(start), 'end': list(end)}
        canonical['distance_m'] = validated['distance_m']
        normalized_speeds.append(canonical)
    for definitions in (normalized_lines, normalized_speeds):
        if len({row['name'] for row in definitions}) != len(definitions):
            raise ValueError('Configured lines or speed sections must have distinct names')
    return {'lines': normalized_lines, 'turns': turns, 'speeds': normalized_speeds}


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def _digest(value):
    return hashlib.sha256(_canonical(value)).hexdigest()


def _read_json(data):
    def distinct(items):
        result = {}
        for key, value in items:
            _require(key not in result, 'Retained record has duplicate fields')
            result[key] = value
        return result

    def reject(_):
        raise RecordingEvidenceError('Retained record contains a nonfinite value')

    return json.loads(data, object_pairs_hook=distinct, parse_constant=reject)


def _uncancelled(cancelled):
    if cancelled is not None and (cancelled() if callable(cancelled) else cancelled.is_set()):
        raise RecordingMeasurementCancelled('Recording measurement was cancelled')


def _file_identity(path):
    info = path.lstat()
    _require(stat.S_ISREG(info.st_mode) and not getattr(info, 'st_file_attributes', 0) & 0x400,
             'Measurement evidence must be a regular owned file')
    return _signature(info)


def _signature(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _handle_signature(stream, path_signature):
    signature = _signature(os.fstat(stream.fileno()))
    # Windows can report different ctime through the file handle and path.
    # Compare those values only within their respective channels.
    _require(signature[:4] == path_signature[:4], 'Recording evidence identity changed')
    return signature


def _open_signature(path, path_signature):
    with path.open('rb') as stream:
        return _handle_signature(stream, path_signature)


def _owned_directory(path):
    for component in (*reversed(path.parents), path):
        info = component.lstat()
        _require(stat.S_ISDIR(info.st_mode) and not getattr(info, 'st_file_attributes', 0) & 0x400,
                 'Measurement directory contains a link or reparse point')


def _receipt(path):
    signature = _file_identity(path)
    with path.open('rb') as stream:
        handle_signature = _handle_signature(stream, signature)
        data = stream.read(_MAX_LINE + 1)
        _require(_handle_signature(stream, signature) == handle_signature, 'Recording receipt changed while being read')
    _require(0 < len(data) <= _MAX_LINE and _file_identity(path) == signature,
             'Recording receipt is oversized or changed during inspection')
    value = _read_json(data)
    _require(type(value) is dict, 'Recording receipt is malformed')
    return value, hashlib.sha256(data).hexdigest()


def _instant(value):
    _require(type(value) is str and len(value) <= 80, 'Recording timestamp is invalid')
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    _require(result.utcoffset() is not None, 'Recording timestamp needs an explicit time zone')
    return result.astimezone(timezone.utc)


def _microseconds(delta):
    return (delta.days * 86400 + delta.seconds) * _SECOND_US + delta.microseconds


def _elapsed(value):
    return _microseconds(_instant(value) - _REPLAY_ORIGIN)


def _verify_worker_execution(run, status, manifest, ready):
    if not any(_EXECUTION_PROFILE in receipt for receipt in (run, status, manifest)):
        _require(ready.get('device') == ready.get('requested_device') == 'cpu',
                 'Recording CPU worker receipt is missing or incompatible')
        return

    profile = run.get(_EXECUTION_PROFILE)
    profiles = (profile, status.get(_EXECUTION_PROFILE), manifest.get(_EXECUTION_PROFILE))
    _require(all(type(value) is dict and type(value.get('use_tf32')) is int and value == profile
                 for value in profiles)
             and profile.keys() == _CUDA_EXECUTION.keys() | {'runtime_manifest_sha256'}
             and all(profile[key] == expected for key, expected in _CUDA_EXECUTION.items())
             and type(profile['runtime_manifest_sha256']) is str
             and re.fullmatch(r'[0-9a-f]{64}', profile['runtime_manifest_sha256']),
             'Recording CUDA execution profile is missing or inconsistent')
    _require(type(ready.get('use_tf32')) is int and 'fallback_reason' in ready and ready['fallback_reason'] is None
             and all(ready.get(key) == expected for key, expected in profile.items()),
             'Recording CUDA worker receipt is missing or incompatible')


def _verify_closed(directory, run, tracks):
    status, status_hash = _receipt(directory / 'status.json')
    manifest, manifest_hash = _receipt(directory / 'manifest.json')
    retention, retention_hash = _receipt(directory / 'retention-manifest.json')
    ready, ready_hash = _receipt(directory / 'worker-ready.json')
    close, close_hash = _receipt(directory / 'close-receipt.json')
    drain, drain_hash = _receipt(directory / 'drain-receipt.json')
    _require(status_hash == run.get('final_status_sha256') and manifest_hash == run.get('run_manifest_sha256')
             and status.get('run_manifest_sha256') == manifest_hash,
             'The terminal run receipts do not match the admitted run')
    _require(all(run.get(key) == status.get(key) for key in _STATUS_FIELDS)
             and all(status.get(key) == manifest.get(key) for key in _IDENTITY),
             'The recording, analysis session, model or configuration does not match')
    frames = status.get('accepted_frames')
    _require(type(frames) is int and frames > 0 and status.get('processed_frames') == frames
             and status.get('rejected_frames') == 0 and status.get('journal_pending') == 0
             and status.get('state') in ('completed', 'stopped') and status.get('drain_state') == 'drained'
             and status.get('error_code') is None and run.get('durable_session_closed') is True
             and run.get('durable_last_frame_id') == frames,
             'Geometry replay requires a fully reconciled and drained source-frame sequence')
    _require(close.get('completed') is True and close.get('worker_alive') is False
             and close.get('ingress_pending') == 0 and close.get('error') is None
             and close.get('session_close', {}).get('session_id') == status['session_id']
             and drain.get('state') == 'drained' and drain.get('last_observed_backlog') == 0,
             'Recording close and drain receipts do not prove the admitted session')
    _require(ready.get('type') == 'ready' and ready.get('session_id') == status['session_id']
             and ready.get('time_provenance', {}).get('mode') == 'source_pts',
             'Recording worker receipt is missing or incompatible')
    _verify_worker_execution(run, status, manifest, ready)
    retained = status['retention']
    _require(retained.get('manifest_sha256') == retention_hash
             and retained.get('sha256') == retention.get('input_sha256') == status['input_sha256']
             and retained.get('bytes') == retention.get('bytes')
             and retention.get('run_id') == status['run_id']
             and retention.get('input_id') == status['input_id']
             and retention.get('retained_file') == 'retained-input.mp4',
             'Retained video does not match the admitted recording')
    _require(type(tracks) is list and len(tracks) <= _MAX_SOURCE_TRACKS and len(tracks) == status.get('persisted_tracks'),
             'Replay requires the original run’s full durable track population')
    by_source = {}
    references = set()
    for track in tracks:
        source_id, track_id = track['source_track_id'], track['track_id']
        _require(type(source_id) is int and 0 < source_id < 2**63 and source_id not in by_source
                 and type(track_id) is str and str(UUID(track_id)) == track_id and track_id not in references,
                 'Durable track identities are invalid or repeated')
        by_source[source_id] = track
        references.add(track_id)
    statuses = {'run_manifest_sha256': manifest_hash, 'final_status_sha256': status_hash,
                'worker_ready_sha256': ready_hash, 'close_receipt_sha256': close_hash,
                'drain_receipt_sha256': drain_hash, 'retention_manifest_sha256': retention_hash}
    return status, ready, by_source, statuses


def _hash_file(path, signature, cancelled):
    hasher = hashlib.sha256()
    with path.open('rb') as stream:
        handle_signature = _handle_signature(stream, signature)
        remaining = signature[2]
        while remaining:
            _uncancelled(cancelled)
            block = stream.read(min(remaining, 1024 * 1024))
            _require(bool(block), 'Recording evidence was truncated during hashing')
            hasher.update(block)
            remaining -= len(block)
        _require(not stream.read(1), 'Recording evidence grew during hashing')
        _require(_handle_signature(stream, signature) == handle_signature, 'Recording evidence changed during hashing')
    _require(_file_identity(path) == signature, 'Recording evidence changed during hashing')
    return hasher.hexdigest()


def _source_id(identity, prefix):
    _require(type(identity) is str and identity.startswith(prefix), 'A track belongs to a different recording session')
    suffix = identity[len(prefix):]
    _require(0 < len(suffix) <= 19 and suffix.isascii() and suffix.isdecimal() and not suffix.startswith('0'),
             'Retained source track identifier is invalid')
    result = int(suffix)
    _require(result < 2**63, 'Retained source track identifier exceeds the supported range')
    return result


def _frame_clock(row, status, base, origin):
    clock = row.get('source_time')
    _require(type(clock) is dict and type(clock.get('pts')) is int
             and -(2**63) <= clock['pts'] < 2**63 and clock['epoch'] == status['source_epoch']
             and clock['time_base_num'] == base.numerator and clock['time_base_den'] == base.denominator
             and ('time_base' not in clock or Fraction(clock['time_base']) == base),
             'Retained frame source clock does not match the terminal run')
    anchor = clock['observation_anchor']
    _require(anchor.get('schema_version') == 1 and anchor.get('anchor_pts') == status['first_pts']
             and anchor.get('epoch') == status['source_epoch']
             and anchor.get('time_base_num') == base.numerator and anchor.get('time_base_den') == base.denominator
             and anchor.get('origin_kind') == status['origin_kind']
             and anchor.get('mapping_method') == 'declared_offline_first_pts'
             and _instant(anchor['anchor_utc']) == origin, 'Retained frame mapping does not match the admitted clock')
    offset = float((clock['pts'] - status['first_pts']) * base)
    elapsed = timedelta(seconds=offset)
    _require(math.isclose(clock['relative_seconds'], offset, rel_tol=1e-12, abs_tol=1e-9)
             and _instant(row['timestamp']) == origin + elapsed,
             'Retained frame time is inconsistent with its native timestamp')
    return clock['pts'], _microseconds(elapsed)


def _project_frame(row, *, frame_id, elapsed_us, origin, prefix, ended_ids, evidence):
    tracking = row['tracking']
    min_hits, lost, ended = tracking['min_hits'], tracking['max_lost_seconds'], tracking['ended_ids']
    _require(tracking['algorithm'] in ('motion_v1', 'motion_v2') and type(min_hits) is int and 2 <= min_hits <= 10
             and type(lost) in (int, float) and .1 <= lost <= 5 and type(ended) is list
             and len(ended) <= _MAX_TRACKS_PER_FRAME and not (row.get('speed') or {}).get('measurements'),
             'Retained tracker configuration is unsupported')
    ended = [_source_id(value, prefix) for value in ended]
    _require(len(set(ended)) == len(ended) and not ended_ids.intersection(ended),
             'Retained track ends are repeated')
    ended_ids.update(ended)
    _require(len(ended_ids) <= _MAX_SOURCE_TRACKS, 'Retained tracker identity limit exceeded')
    raw_objects = row['objects']
    _require(type(raw_objects) is list and len(raw_objects) <= _MAX_TRACKS_PER_FRAME,
             'Retained frame contains too many track observations')
    result = []
    seen = set()
    for obj in raw_objects:
        source = _source_id(obj['track_id'], prefix)
        box, label, confirmed, observed = obj['box'], obj['label'], obj['confirmed'], obj.get('observed')
        first, hits = obj['first_frame_id'], obj['track_hits']
        _require(source not in seen and source not in ended_ids and label in _LABELS
                 and type(confirmed) is bool and type(observed) is bool
                 and type(first) is int and 1 <= first <= frame_id and type(hits) is int
                 and 1 <= hits <= frame_id-first+1 and confirmed == (hits >= min_hits)
                 and type(box) is list and len(box) == 4
                 and all(type(point) in (int, float) and 0 <= point <= 1 for point in box)
                 and box[0] <= box[2] and box[1] <= box[3], 'Retained track observation is malformed')
        seen.add(source)
        if confirmed:
            first_us = _microseconds(_instant(obj['first_seen_at']) - origin)
            previous = evidence.get(source)
            _require(previous is None or (first, first_us) == previous[:2],
                     'Retained track changes its first observation')
            evidence[source] = (first, first_us, frame_id, max(hits, previous[3] if previous else 0), label, elapsed_us)
            _require(len(evidence) <= _MAX_SOURCE_TRACKS, 'Retained tracker identity limit exceeded')
        result.append([source, label, box, confirmed, observed])
    return [ended, result]


def _write_projection(trace, trace_signature, output, status, ready, tracks, cancelled):
    base = Fraction(status['time_base_num'], status['time_base_den'])
    origin = _instant(status['origin'])
    prefix = status['session_id'] + ':'
    _require(origin == _instant(status['observed_start']), 'Recording has no verified first observation time')
    hasher, compact_hash = hashlib.sha256(), hashlib.sha256()
    evidence, ended_ids = {}, set()
    frames, decoded_frames = 0, 0
    prior_pts, prior_us, dimensions, tracker = None, None, None, None
    with read_worker(trace) as raw, output.open('wb') as compact:
        handle_signature = _handle_signature(raw, trace_signature)
        header = raw.readline(_MAX_LINE + 1)
        _require(len(header) <= _MAX_LINE and header.endswith(b'\n'),
                 'Retained worker log does not match its worker receipt')
        actual_ready = _read_json(header)
        _require(actual_ready == ready and (_EXECUTION_PROFILE not in status or type(actual_ready.get('use_tf32')) is int),
                 'Retained worker log does not match its worker receipt')
        hasher.update(header)
        while data := raw.readline(_MAX_LINE + 1):
            _uncancelled(cancelled)
            _require(len(data) <= _MAX_LINE and data.endswith(b'\n'), 'Retained worker record is oversized or incomplete')
            hasher.update(data)
            row = _read_json(data)
            frames += 1
            dimensions_now = (row['width'], row['height'])
            tracker_now = tuple(row['tracking'][key] for key in ('algorithm', 'min_hits', 'max_lost_seconds'))
            _require(frames <= status['accepted_frames'] and row['type'] == 'frame'
                     and row['session_id'] == status['session_id'] and type(row['frame_id']) is int
                     and row['frame_id'] == frames and all(type(v) is int and 0 < v <= 16384 for v in dimensions_now)
                     and (dimensions is None or dimensions == dimensions_now)
                     and (tracker is None or tracker == tracker_now), 'Retained frames are incomplete or out of order')
            pts, elapsed_us = _frame_clock(row, status, base, origin)
            _require((prior_pts is None and pts == status['first_pts'] and elapsed_us == 0)
                     or (prior_pts is not None and pts > prior_pts and elapsed_us > prior_us),
                     'Retained frame presentation times are not strictly increasing')
            decoded_now = row.get('source_frames_decoded', frames)
            _require(type(row.get('frames_replaced', 0)) is int and row.get('frames_replaced', 0) == 0
                     and type(decoded_now) is int and decoded_frames <= decoded_now
                     and frames <= decoded_now < 2**63,
                     'Retained worker skipped source frames')
            decoded_frames = decoded_now
            projected = _project_frame(row, frame_id=frames, elapsed_us=elapsed_us, origin=origin, prefix=prefix,
                                       ended_ids=ended_ids, evidence=evidence)
            normalized = _canonical([pts, elapsed_us, *projected]) + b'\n'
            compact.write(normalized)
            compact_hash.update(normalized)
            prior_pts, prior_us, dimensions, tracker = pts, elapsed_us, dimensions_now, tracker_now
        _require(_handle_signature(raw, trace_signature) == handle_signature, 'The retained worker log changed during projection')
    _require(_file_identity(trace) == trace_signature and frames == status['accepted_frames']
             and (decoded_frames == frames or status['state'] == 'stopped')
             and prior_us == _microseconds(_instant(status['observed_end']) - origin)
             and evidence.keys() == tracks.keys(), 'Retained sequence does not reconcile to the durable run')
    for source, track in tracks.items():
        first, first_us, last, hits, label, last_us = evidence[source]
        expected = (first, first_us, last, last_us, hits, label)
        _require(tuple(track[key] for key in _TRACK_PROOF) == expected,
                 f'Retained observations disagree with durable source track {source}')
    return {'raw_log_sha256': hasher.hexdigest(), 'trajectory_sha256': compact_hash.hexdigest(),
            'frames': frames, 'tracks': len(tracks), 'source_width': dimensions[0], 'source_height': dimensions[1],
            'first_pts': status['first_pts'], 'last_pts': prior_pts, 'last_elapsed_us': prior_us,
            'time_base_num': base.numerator, 'time_base_den': base.denominator,
            'tracker': {'algorithm': tracker[0], 'min_hits': tracker[1], 'max_lost_seconds': tracker[2]},
            'evidence_status': 'legacy_log_reconciled_without_original_log_digest'}


def _linked_binding(cache, media, status, receipts):
    """A previously published projection wins over a later NTFS hard-link timestamp."""
    index = cache.parent / 'observed-facts-v1'
    if media.lstat().st_nlink < 2 or not index.exists():
        return None
    _owned_directory(index)
    binding = _receipt(index / 'receipt.json')[0]['binding']
    key = binding['projection_id']
    _require(binding['mode'] == 'observed_v1' and isinstance(key, str)
             and re.fullmatch(r'[0-9a-f]{64}', key) and all(binding[k] == v for k, v in receipts.items()),
             'Inconsistent observed recording binding')
    digest = status['input_sha256']
    _require(re.fullmatch(r'[0-9a-f]{64}', digest), 'Invalid shared recording digest')
    master = media.parents[2] / 'media' / 'sha256' / (digest + '.mp4')
    _owned_directory(master.parent)
    _require(_file_identity(master) == _file_identity(media), 'Shared recording master changed')
    return binding


def _same_linked_fingerprint(previous, current):
    # A new NTFS name updates ChangeTime reported through an open handle.
    # Never discard the path identity, last-write time, worker identity or track proof.
    handle = previous.get('video_handle_identity')
    return (type(handle) is list and len(handle) == 5 and type(handle[-1]) is int
            and handle[:4] == current['video_handle_identity'][:4]
            and previous == {**current, 'video_handle_identity': handle})


def _projection(directory, cache, status, ready, tracks, receipts, cancelled, *, allow_build=True):
    trace, media = worker_path(directory), directory / 'retained-input.mp4'
    trace_signature, media_signature = _file_identity(trace), _file_identity(media)
    trace_handle, media_handle = _open_signature(trace, trace_signature), _open_signature(media, media_signature)
    _require(media_signature[2] == status['retention']['bytes'], 'Retained recording has changed size')
    fingerprint = {'version': _VERSION, 'run_id': status['run_id'],
                   'run_receipts': receipts, 'source_sha256': status['input_sha256'],
                   'worker_identity': trace_signature, 'video_identity': media_signature,
                   'worker_handle_identity': trace_handle, 'video_handle_identity': media_handle,
                   'track_proof_sha256': _digest([[key, *(tracks[key][name] for name in _TRACK_PROOF)]
                                                   for key in sorted(tracks)])}
    key = _digest(fingerprint)
    binding = _linked_binding(cache, media, status, receipts)
    if binding and binding['projection_id'] != key:
        sealed = binding['projection_id']
        previous, _ = _receipt(cache / f'{sealed}.json')
        original, source = previous['fingerprint'], previous['source']
        compact = cache / f'{sealed}.ndjson'
        _require(_digest(original) == sealed and _same_linked_fingerprint(original, fingerprint)
                 and source['trajectory_sha256'] == binding['trajectory_sha256']
                 and source['input_sha256'] == status['input_sha256']
                 and source['run_id'] == status['run_id']
                 and all(source[k] == v for k, v in receipts.items()),
                 'The sealed recording projection has changed')
        _require(_hash_file(media, media_signature, cancelled) == status['input_sha256']
                 and _open_signature(media, media_signature) == media_handle
                 and _hash_file(compact, _file_identity(compact), cancelled) == source['trajectory_sha256'],
                 'Shared recording or trajectory failed its saved SHA-256')
        return compact, source
    compact_path, manifest_path = cache / f'{key}.ndjson', cache / f'{key}.json'
    if manifest_path.exists():
        previous, _ = _receipt(manifest_path)
        _require(previous.get('fingerprint') == fingerprint and compact_path.is_file(),
                 'The cached recording projection is inconsistent')
        return compact_path, previous['source']
    if not allow_build:
        return None, None
    # Make the renderer independent from recurring 4 GB scans. A projection is
    # visible only after media and complete retained trajectory validation.
    with TemporaryDirectory(dir=cache) as staging:
        tmp = Path(staging)
        _require(_hash_file(media, media_signature, cancelled) == status['input_sha256'],
                 'Retained recording failed its admitted SHA-256 check')
        source = _write_projection(trace, trace_signature, tmp / 'frames', status, ready, tracks, cancelled)
        _require(_file_identity(media) == media_signature and _open_signature(media, media_signature) == media_handle
                 and _open_signature(trace, trace_signature) == trace_handle, 'Retained evidence changed during projection')
        source['trajectory_bytes'] = (tmp / 'frames').stat().st_size
        source.update(receipts, input_sha256=status['input_sha256'], run_id=status['run_id'],
                      source_epoch=status['source_epoch'], time_basis='elapsed_native_video_pts')
        (tmp / 'manifest').write_bytes(_canonical({'fingerprint': fingerprint, 'source': source}))
        os.replace(tmp / 'frames', compact_path)
        os.replace(tmp / 'manifest', manifest_path)
    return compact_path, source


def _event(track, source_track_id, *, kind, name, direction, elapsed_us, frame_before, frame_after, **details):
    assigned = track.get('review_status') == 'assigned' and track.get('review_origin') == 'operator_entry'
    return {'kind': kind, 'line_or_route': name, 'direction': direction, 'elapsed_us': elapsed_us,
            'track_id': track['track_id'], 'source_track_id': source_track_id,
            'study_class': track.get('study_class') if assigned else None, 'frame_before': frame_before,
            'frame_after': frame_after, **details}


def _elapsed_coverage(observed_ranges, start, end, *, width_us=_QUARTER_US):
    """Intersect half-open observed ranges with elapsed bins at the requested resolution."""
    rows = []
    first_bin = start - (start % width_us)
    index = 0
    for bucket in range(first_bin, end, width_us):
        lower, upper = max(start, bucket), min(end, bucket + width_us)
        observed = 0
        while index < len(observed_ranges) and observed_ranges[index][1] <= lower:
            index += 1
        for offset in range(index, len(observed_ranges)):
            range_start, range_end = observed_ranges[offset]
            if range_start >= upper:
                break
            observed += max(0, min(range_end, upper) - max(range_start, lower))
        rows.append({'start_us': lower, 'end_us': upper, 'observed_us': observed,
                     'status': 'incomplete' if observed < upper - lower else
                               'partial' if upper - lower < width_us else 'observed'})
    return rows


def _directional_summaries(config, events, coverage, approaches):
    observed = sum(row['observed_us'] for row in coverage)
    complete = observed > 0 and not any(row['status'] == 'incomplete' for row in coverage)
    status = 'observed' if complete else 'partial_observation' if observed else 'no_observation'
    counts = Counter((event['kind'], event['line_or_route'], event['direction']) for event in events)

    def counted(kind, name, direction, **details):
        count = counts[kind, name, direction]
        return {'line_or_route': name, 'direction': direction,
                'count': count if count or complete else None, 'status': status, **details}

    passage_rows = [counted('passage', row['name'], direction) for row in config['lines']
                    for direction in (row['positive_label'], row['negative_label'])]
    turn_rows = []
    for route in config['turns']['routes'] if config['turns'] else ():
        a, b = route['from_approach'], route['to_approach']
        turn_rows.append(counted('turn', _route_name(approaches, a, b), route['turn'],
                                 from_approach=a, to_approach=b))
    speed_values = {}
    for row in events:
        if row['kind'] == 'speed':
            speed_values.setdefault((row['line_or_route'], row['direction']), []).append(row['speed_kmh'])
    speed_rows = []
    for section in config['speeds']:
        for direction in ('a_to_b', 'b_to_a'):
            values = sorted(speed_values.get((section['name'], direction), []))
            n = len(values)
            position = (n-1)*.85
            left = int(position)
            p85 = values[left] + (position-left)*(values[min(n-1, left+1)]-values[left]) if n else None
            speed_rows.append({'line_or_route': section['name'], 'direction': direction, 'n': n,
                               'mean_kmh': math.fsum(values) / n if n else None, 'p85_kmh': p85,
                               'status': 'exploratory' if n else 'no_valid_traversals',
                               'calibration_reference': section['reference'], 'distance_m': section['distance_m']})
    return {'passages': passage_rows, 'turns': turn_rows, 'speeds': speed_rows}


def _route_name(approaches, a, b):
    return f'{approaches[a]} → {approaches[b]}'


def _replay(compact, source, status, tracks, geometry, start, end, cancelled):
    lines = [(line, passage_engine.validate_config(_gate_fields(line)), {})
             for line in geometry['lines']]
    turning = turning_engine.prepare(_turn_fields(geometry['turns'])) if geometry['turns'] else None
    approaches = {row['key']: row['label'] for row in turning.config['approaches']} if turning else {}
    turning_state = {}
    speeds = [(row, SpeedTracker(_speed_fields(row))) for row in geometry['speeds']]
    base = Fraction(source['time_base_num'], source['time_base_den'])
    first = source['first_pts'] * base
    session, camera = status['session_id'], status['camera_id']
    ranges, events = [], []
    last_us, range_start, frames = None, 0, 0
    cache_hash, cache_signature = hashlib.sha256(), _file_identity(compact)
    _require(cache_signature[2] == source['trajectory_bytes'], 'Cached trajectory has a different size')

    def add(event):
        if start <= event['elapsed_us'] < end:
            _require(len(events) < _MAX_EVENTS, 'Configured report exceeds the replay event capacity')
            events.append(event)

    with compact.open('rb') as stream:
        handle_signature = _handle_signature(stream, cache_signature)
        while raw := stream.readline(_MAX_LINE + 1):
            _uncancelled(cancelled)
            _require(len(raw) <= _MAX_LINE and raw.endswith(b'\n'), 'Cached trajectory is oversized or incomplete')
            cache_hash.update(raw)
            pts, elapsed_us, ended, objects = json.loads(raw)
            frames += 1
            _require(frames <= source['frames'], 'Cached trajectory contains extra frames')
            if last_us is not None and elapsed_us - last_us > _GAP_US:
                ranges.append((range_start, last_us + 1))
                range_start = elapsed_us
            last_us = elapsed_us
            now = _REPLAY_ORIGIN + timedelta(microseconds=elapsed_us)
            for identifier in ended:
                for _, _, states in lines:
                    states.pop(identifier, None)
                turning_state.pop(identifier, None)
            rows_for_speed = [] if speeds else None
            for identifier, label, box, confirmed, observed in objects:
                track = tracks.get(identifier)
                if track is None:
                    # An ID never admitted by the durable writer may only have
                    # tentative observations. There are no result events for it.
                    continue
                if label not in passage_engine.VEHICLE_LABELS or box[0] == box[2] or box[1] == box[3]:
                    for _, _, states in lines:
                        states.pop(identifier, None)
                    turning_state.pop(identifier, None)
                    continue
                if rows_for_speed is not None:
                    rows_for_speed.append({'track_id': identifier, 'label': label,
                                           'box': box, 'confirmed': confirmed, 'observed': observed})
                if not observed:
                    continue
                for line, gate, states in lines:
                    states[identifier], found = passage_engine._advance_validated(
                        gate, states.get(identifier), box=box, frame_id=frames, timestamp=now,
                        confirmed=confirmed, copy_state=False)
                    for crossing in found:
                        direction = line['positive_label'] if crossing['direction'] == 'negative_to_positive' else line['negative_label']
                        add(_event(track, identifier, kind='passage', name=line['name'], direction=direction,
                                   elapsed_us=_elapsed(crossing['crossed_at']), frame_before=crossing['frame_before'],
                                   frame_after=crossing['frame_after'], occurrence_index=crossing['crossing_index']))
                if turning:
                    turning_state[identifier], found = turning_engine.advance(
                        turning, turning_state.get(identifier), box=box, frame_id=frames,
                        timestamp=now, confirmed=confirmed)
                    for movement in found:
                        a, b = movement['from_approach'], movement['to_approach']
                        add(_event(track, identifier, kind='turn', name=_route_name(approaches, a, b),
                                   direction=movement['turn'], elapsed_us=_elapsed(movement['entered_at']),
                                   frame_before=movement['entry_frame_before'], frame_after=movement['entry_frame_after'],
                                   from_approach=a, to_approach=b, occurrence_index=movement['occurrence_index'],
                                   exit_elapsed_us=_elapsed(movement['exited_at']),
                                   exit_frame_before=movement['exit_frame_before'], exit_frame_after=movement['exit_frame_after']))
            for speed, engine in speeds:
                result = engine.observe_frame(camera_id=camera, session_id=session, frame_id=frames, boxes=rows_for_speed,
                                              source_time={'epoch': status['source_epoch'], 'pts': pts,
                                                           'time_base_num': base.numerator, 'time_base_den': base.denominator})
                for measurement in result['measurements']:
                    identifier = int(measurement['track_id'])
                    hits = measurement['crossings']
                    elapsed_by_gate = {hit['gate']: round((Fraction(hit['source_seconds_rational'])-first)*_SECOND_US)
                                       for hit in hits}
                    add(_event(tracks[identifier], identifier, kind='speed', name=speed['name'],
                               direction=measurement['direction'], elapsed_us=max(elapsed_by_gate.values()),
                               frame_before=hits[1]['before']['frame_id'], frame_after=hits[1]['after']['frame_id'],
                               gate_a_us=elapsed_by_gate['a'], gate_b_us=elapsed_by_gate['b'],
                               speed_kmh=measurement['speed_kmh'], measurement_id=measurement['measurement_id'],
                               measurement_status='exploratory', timing_bounds=measurement['timing_bounds']))
        _require(_handle_signature(stream, cache_signature) == handle_signature, 'Cached trajectory changed during replay')
    _require(_file_identity(compact) == cache_signature and cache_hash.hexdigest() == source['trajectory_sha256']
             and frames == source['frames'] and last_us == source['last_elapsed_us'],
             'Cached trajectory does not match its sealed projection')
    ranges.append((range_start, last_us + 1))
    coverage = _elapsed_coverage(ranges, start, end)
    minutes = _elapsed_coverage(ranges, start, end, width_us=60 * _SECOND_US)
    events.sort(key=lambda row: (row['elapsed_us'], row['kind'], row['line_or_route'], row['direction'],
                                 row['source_track_id'], row['frame_after']))
    return events, coverage, minutes, _directional_summaries(geometry, events, coverage, approaches)


def measure_recording(run_directory: Path, cache_directory: Path, run: dict, tracks: list[dict], config: dict,
                      *, start_us: int, end_us: int, cancelled=None) -> dict:
    """Calculate independent configured measures from a reconciled CPU recording."""
    geometry = validate_measurement_config(config)
    if not any(geometry.values()):
        return {'events': [], 'coverage': [], 'summaries': {'passages': [], 'turns': [], 'speeds': []},
                'source': None, 'config': geometry}
    if type(start_us) is not int or type(end_us) is not int or not 0 <= start_us < end_us:
        raise ValueError('Select an increasing elapsed measurement range')
    directory = Path(os.path.abspath(run_directory))
    cache = Path(os.path.abspath(cache_directory))
    try:
        _uncancelled(cancelled)
        _owned_directory(directory)
        cache.mkdir(parents=True, exist_ok=True)
        _owned_directory(cache)
        status, ready, track_map, receipts = _verify_closed(directory, run, tracks)
        _require(end_us <= _microseconds(_instant(status['observed_end']) - _instant(status['observed_start'])) + 1,
                 'The selected measurement range exceeds the analyzed video')
        compact, source = _projection(directory, cache, status, ready, track_map, receipts, cancelled)
        events, coverage, minutes, summaries = _replay(
            compact, source, status, track_map, geometry, start_us, end_us, cancelled)
        return {'events': events, 'coverage': coverage, 'minute_coverage': minutes, 'summaries': summaries, 'config': geometry,
                'source': {**source, 'geometry_sha256': _digest(geometry), 'geometry_policy_version': _VERSION,
                           'selected_start_us': start_us, 'selected_end_us': end_us,
                           'scope': 'operator_configured_video_view_elapsed_only', 'field_accepted': False}}
    except RecordingMeasurementCancelled:
        raise
    except (KeyError, AttributeError, TypeError, ValueError, OverflowError, ZeroDivisionError, RecursionError, OSError) as error:
        if isinstance(error, RecordingEvidenceError):
            raise
        raise RecordingEvidenceError('Retained recording evidence could not be safely reconciled') from error
