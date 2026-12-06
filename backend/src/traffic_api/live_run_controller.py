"""Private browser-frame orchestration; no global app or database construction.

Capture ownership, processed receipts and immutable closed segments are separate.
Only the injected kernel owns a child; this module never opens a media source.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import sqlite3
import threading
import time
from uuid import UUID, uuid4
from urllib.parse import quote

from sqlalchemy import func, select, text

from traffic_api.live_frame_protocol import (
    AnalysisBusy, LiveProtocolError, canonical_json, decode_jpeg, format_utc,
    parse_utc, sha256_json, validate_request,
)
from traffic_api.models import (AnalysisSession, Camera, CountingLine, ModelVersion,
    OperatorReview, PassageEvent, TurningConfiguration, TurningEvent, VehicleTrack)
from traffic_api.operator_reviews import ReviewScope, get_review_history
from traffic_api.passage_engine import (config_sha256 as counting_hash,
    validate_config as validate_counting, validate_context as counting_context)
from traffic_api.persistence import TrackWriter
from traffic_api.prototype_run_controller import PrototypeRunError
from traffic_api.turning_engine import (config_sha256 as turning_hash,
    validate_config as validate_turning, validate_context as turning_context)


_SHA = re.compile(r'[0-9a-f]{64}\Z')
_TERMINAL = {'stopped', 'expired', 'failed'}
_CONTROL = 64 * 1024
_INDEX = 1024 * 1024
_LEDGER = 256 * 1024 * 1024
_RECORD = 16 * 1024
_START = {'schema_version', 'operation_id', 'source_epoch', 'source_width',
          'source_height', 'capture_origin', 'source_label'}
_GEOMETRY = {'schema_version', 'operation_id', 'expected_segment_revision',
             'source_epoch', 'source_width', 'source_height', 'counting_config', 'turning_config'}


class LiveRunError(PrototypeRunError):
    pass


def _require(condition, code='invalid_live_request', status=422):
    if not condition:
        raise LiveRunError(status, code)


def _uuid(value):
    try:
        _require(type(value) is str and str(UUID(value)) == value)
        return value
    except (ValueError, TypeError, AttributeError):
        raise LiveRunError(422, 'invalid_live_request') from None


def _hash(value):
    return type(value) is str and _SHA.fullmatch(value) is not None


def _dimensions(width, height):
    _require(type(width) is int and type(height) is int and
             1 <= width <= 4096 and 1 <= height <= 4096 and width * height <= 8388608)


def _schema(value, fields):
    _require(type(value) is dict and set(value) == fields and
             type(value.get('schema_version')) is int and value['schema_version'] == 1)


def _read_json(path, maximum):
    try:
        with path.open('rb') as handle:
            data = handle.read(maximum + 1)
        _require(len(data) <= maximum, 'live_integrity_conflict', 409)
        def pairs(items):
            result = {}
            for key, item in items:
                if key in result:
                    raise ValueError('duplicate')
                result[key] = item
            return result
        def invalid(_):
            raise ValueError('nonfinite')
        value = json.loads(data, object_pairs_hook=pairs, parse_constant=invalid)
        _require(type(value) is dict and canonical_json(value) == data,
                 'live_integrity_conflict', 409)
        return value, hashlib.sha256(data).hexdigest()
    except LiveRunError:
        raise
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
        raise LiveRunError(409, 'live_integrity_conflict') from None


def _publish(path, value, maximum, *, immutable=True):
    """Durable same-file publication; retry only Windows sharing/access denial."""
    data = canonical_json(value)
    _require(len(data) <= maximum, 'live_resource_limit', 503)
    if immutable and path.exists():
        with path.open('rb') as handle:
            _require(handle.read(maximum + 1) == data, 'live_integrity_conflict', 409)
        return hashlib.sha256(data).hexdigest()
    temporary = path.with_name('.' + path.name + '.' + uuid4().hex + '.tmp')
    try:
        with temporary.open('xb') as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        deadline = time.monotonic() + .5
        while True:
            try:
                os.replace(temporary, path)
                break
            except PermissionError as error:
                if os.name != 'nt' or getattr(error, 'winerror', None) not in (5, 32, 33):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(.01, remaining))
                if time.monotonic() >= deadline:
                    raise
        return hashlib.sha256(data).hexdigest()
    finally:
        if temporary.exists():
            temporary.unlink()


@dataclass
class _Owner:
    run_id: str
    payload: dict
    digest: str
    lease_until: float
    segment: dict
    kernel: object = None
    writer: object = None
    state: str = 'preparing'
    drain_state: str = 'pending'
    error: str | None = None
    child_exited: bool = False
    cancel: threading.Event = field(default_factory=threading.Event)
    startup_done: threading.Event = field(default_factory=threading.Event)
    operation: threading.Lock = field(default_factory=threading.Lock)
    publication: threading.Lock = field(default_factory=threading.Lock)
    cleanup: threading.Lock = field(default_factory=threading.Lock)
    stop_operations: dict = field(default_factory=dict)
    geometry_operations: dict = field(default_factory=dict)
    pending: dict | None = None
    last_receipt: dict | None = None
    metrics_at: float = -math.inf
    stop_reason: str = 'user_stop'
    stop_scheduled: bool = False


class LiveRunController:
    def __init__(self, *, session_factory, site_id, model_id, model_sha256,
                 kernel_factory, analysis_slot, private_root, monotonic=None):
        self._sessions = session_factory
        self._site = _uuid(str(site_id))
        self._model = _uuid(str(model_id))
        _require(_hash(model_sha256))
        self._model_sha = model_sha256
        self._kernel_factory, self._slot = kernel_factory, analysis_slot
        self._clock = monotonic or time.monotonic
        self.private_root = Path(private_root).absolute()
        _require(self.private_root.resolve() == self.private_root and self.private_root.is_dir(),
                 'live_private_root_required', 503)
        self._lock = threading.RLock()  # Memory only; never spans I/O or kernel waits.
        self._owners, self._starts = {}, {}
        self._closing = threading.Event()
        self._root = self._owned(self.private_root / 'live-runs')
        self._root.mkdir(exist_ok=True)
        self._restore()
        self._lease_thread = threading.Thread(target=self._lease_watch, daemon=True)
        self._lease_thread.start()

    def _owned(self, path, *, regular=False):
        path = Path(path)
        try:
            relative = path.relative_to(self.private_root)
            current = self.private_root
            for component in relative.parts:
                current = current / component
                if current.exists() or current.is_symlink():
                    info = current.lstat()
                    _require(not stat.S_ISLNK(info.st_mode) and not
                        (getattr(info, 'st_file_attributes', 0) & 0x400),
                        'live_integrity_conflict', 409)
            _require(path.resolve() == path and path.is_relative_to(self.private_root),
                     'live_integrity_conflict', 409)
            if regular:
                _require(stat.S_ISREG(path.stat().st_mode), 'live_integrity_conflict', 409)
            return path
        except (OSError, ValueError):
            raise LiveRunError(409, 'live_integrity_conflict') from None

    def _directory(self, owner_id, segment_id=None):
        path = self._root / _uuid(owner_id)
        if segment_id is not None:
            path = path / 'segments' / _uuid(segment_id)
        return self._owned(path)

    def _identity(self, owner, segment=None):
        manifest = (segment or owner.segment)['manifest']
        return {key: manifest[key] for key in ('camera_id', 'session_id', 'source_epoch',
            'capture_origin', 'geometry_sha256')} | {
            'run_id': owner.run_id, 'segment_run_id': manifest['segment_run_id'],
            'segment_revision': manifest['geometry_revision']}

    def _new_segment(self, owner_id, payload, revision, after_sequence, configs=None):
        sid, segment_id, camera_id = (str(uuid4()) for _ in range(3))
        counting, turning = None, None
        if configs is not None:
            line_id, turn_id = str(uuid4()), str(uuid4())
            counting = counting_context({'version': 1, 'lines': [{'id': line_id,
                'config': configs[0], 'config_sha256': counting_hash(configs[0])}]})
            turning = turning_context({'version': 1, 'configuration_id': turn_id,
                'config': configs[1], 'config_sha256': turning_hash(configs[1])})
        geometry = {'schema_version': 1, 'configured': revision > 0,
            'geometry_revision': revision, 'source_width': payload['source_width'],
            'source_height': payload['source_height'],
            'counting_context': counting, 'turning_context': turning}
        geometry_sha = sha256_json(geometry) if revision else None
        config_sha = sha256_json({'camera_id': camera_id, 'model_id': self._model,
            'model_sha256': self._model_sha, 'counting_context': counting, 'turning_context': turning})
        manifest = {'schema_version': 2, 'owner_run_id': owner_id, 'segment_run_id': segment_id,
            'source_kind': 'browser_live', 'capture_origin': payload['capture_origin'],
            'camera_id': camera_id, 'session_id': sid, 'source_epoch': payload['source_epoch'],
            'model_id': self._model, 'model_sha256': self._model_sha,
            'geometry_revision': revision, 'geometry_sha256': geometry_sha,
            'geometry_effective_frame_id': 1, 'effective_after_sequence': after_sequence,
            'clock_basis': 'server_receive_utc', 'source_width': payload['source_width'],
            'source_height': payload['source_height'], 'config_sha256': config_sha}
        metrics = {'segment_run_id': segment_id, 'camera_id': camera_id, 'session_id': sid,
            'geometry_revision': revision, 'geometry_sha256': geometry_sha,
            'counts_state': 'configured' if revision else 'setup_required', 'accepted_frames': 0,
            'journal_pending': None, 'durable_last_frame_id': None, 'persisted_tracks': 0,
            **{name: 0 if revision else None for name in ('passages', 'turns', 'left', 'through', 'right')}}
        return {'manifest': manifest, 'geometry': geometry, 'metrics': metrics,
            'index': {'schema_version': 2, 'run_id': segment_id, 'camera_id': camera_id,
                'session_id': sid, 'candidates': {}, 'images': {}, 'capped': False},
            'ledger_bytes': 0, 'rows': 0, 'first_sequence': None, 'last_sequence': None,
            'observed_start': None, 'observed_end': None, 'processed': 0, 'rejected': 0,
            'ended': False, 'finalized': False}

    def _prepare_segment(self, owner, segment):
        manifest, geometry = segment['manifest'], segment['geometry']
        directory = self._directory(owner.run_id, manifest['segment_run_id'])
        directory.mkdir(parents=True, exist_ok=True)
        self._owned(directory)
        with self._sessions() as db:
            model = db.get(ModelVersion, UUID(self._model))
            _require(model is not None and model.weights_sha256 == manifest['model_sha256'],
                     'live_model_unavailable', 503)
            db.add(Camera(id=UUID(manifest['camera_id']), site_id=UUID(self._site),
                name='TEST_ONLY live ' + manifest['segment_run_id'],
                media_path='live-test-' + manifest['segment_run_id'],
                is_enabled=False, is_active=False, credential_ref=None))
            if geometry['configured']:
                line = geometry['counting_context']['lines'][0]
                turn = geometry['turning_context']
                db.add(CountingLine(id=UUID(line['id']), camera_id=UUID(manifest['camera_id']),
                    name='Live counting geometry', version=manifest['geometry_revision'], enabled=True,
                    config=line['config'], config_sha256=line['config_sha256']))
                db.add(TurningConfiguration(id=UUID(turn['configuration_id']),
                    camera_id=UUID(manifest['camera_id']), name='Live turning geometry',
                    version=manifest['geometry_revision'], enabled=True,
                    config=turn['config'], config_sha256=turn['config_sha256']))
            db.commit()
        _publish(self._owned(directory / 'manifest.json'), manifest, _CONTROL)
        _publish(self._owned(directory / 'geometry.json'), geometry, _CONTROL)
        with self._owned(directory / 'accepted-frames.ndjson').open('xb') as handle:
            handle.flush()
            os.fsync(handle.fileno())
        writer = TrackWriter('trusted-injected-session-factory', directory / 'journal.sqlite',
                             session_factory=self._sessions)
        # No AnalysisSession is precreated: its started_at comes from FIRST submit.
        writer.prepare_capture(UUID(manifest['camera_id']), UUID(self._model),
            counting_context=geometry['counting_context'], turning_context=geometry['turning_context'])
        writer.open()
        return writer

    def _persist_owner(self, owner):
        # Publication can wait for another publication; cancellation never does.
        with owner.publication:
            with self._lock:
                value = {'schema_version': 1, 'run_id': owner.run_id, 'start_request': deepcopy(owner.payload),
                    'start_sha256': owner.digest, 'state': owner.state, 'drain_state': owner.drain_state,
                    'child_exited': owner.child_exited, 'error_code': owner.error,
                    'segment_run_id': owner.segment['manifest']['segment_run_id'],
                    'geometry_operations': deepcopy(owner.geometry_operations),
                    'stop_operations': deepcopy(owner.stop_operations)}
            directory = self._directory(owner.run_id)
            directory.mkdir(parents=True, exist_ok=True)
            _publish(self._owned(directory / 'owner.json'), value, _CONTROL, immutable=False)

    def start(self, payload):
        _schema(payload, _START)
        _uuid(payload['operation_id']); _uuid(payload['source_epoch'])
        _dimensions(payload['source_width'], payload['source_height'])
        _require(payload['capture_origin'] in ('browser_video', 'automated_fixture') and
            type(payload['source_label']) is str and 1 <= len(payload['source_label']) <= 120 and
            payload['source_label'].isprintable() and bool(payload['source_label'].strip()))
        current = deepcopy(payload)
        digest = sha256_json(current)
        with self._lock:
            _require(not self._closing.is_set(), 'live_controller_closed', 409)
            existing = self._starts.get(current['operation_id'])
            if existing is not None:
                _require(existing[0] == digest, 'live_operation_conflict', 409)
                owner = self._owners.get(existing[1])
                if owner is not None:
                    return self._view(owner)
                saved_owner_id = existing[1]
            else:
                saved_owner_id = None
        if saved_owner_id is not None:
            return self._saved_owner_view(saved_owner_id)
        with self._lock:
            # Recheck after the read-only cold-owner branch released the lock.
            existing = self._starts.get(current['operation_id'])
            if existing is not None:
                _require(existing[0] == digest, 'live_operation_conflict', 409)
                return self._view(self._owners[existing[1]])
            run_id = str(uuid4())
            try:
                self._slot.acquire('live', run_id)
            except AnalysisBusy:
                raise LiveRunError(409, 'analysis_busy') from None
            owner = _Owner(run_id, current, digest, self._clock() + 30,
                self._new_segment(run_id, current, 0, 0))
            self._owners[run_id] = owner
            self._starts[current['operation_id']] = (digest, run_id)
        try:
            # Trusted factory constructs the B1 owner; actual startup runs below.
            kernel = self._kernel_factory(self._identity(owner))
            with self._lock:
                owner.kernel = kernel
            self._persist_owner(owner)
            thread = threading.Thread(target=self._startup, args=(owner,), daemon=True)
            thread.start()
        except Exception:
            owner.startup_done.set()
            self._request_stop(owner, 'startup_failed', error='live_worker_unavailable')
            raise LiveRunError(503, 'live_worker_unavailable') from None
        return self._view(owner)

    def _startup(self, owner):
        try:
            # Even a pre-start Stop records the allocated EMPTY segment, never a
            # fabricated PG session. Cleanup waits for this bounded preparation.
            writer = self._prepare_segment(owner, owner.segment)
            with self._lock:
                owner.writer = writer
            if owner.cancel.is_set():
                return
            owner.kernel.start(self._identity(owner))
            with self._lock:
                if not owner.cancel.is_set():
                    owner.state = 'tracking'
            self._persist_owner(owner)
        except Exception:
            self._request_stop(owner, 'startup_failed', error='live_worker_unavailable')
        finally:
            owner.startup_done.set()

    def _owner(self, run_id):
        run_id = _uuid(run_id)
        with self._lock:
            owner = self._owners.get(run_id)
        _require(owner is not None, 'live_owner_unavailable', 404)
        return owner

    def _view(self, owner):
        with self._lock:
            return {'schema_version': 1, 'run_id': owner.run_id,
                'start_operation_id': owner.payload['operation_id'],
                'source_epoch': owner.payload['source_epoch'],
                'capture_origin': owner.payload['capture_origin'], 'state': owner.state,
                'lease_seconds_remaining': 0 if owner.cancel.is_set() else max(0, owner.lease_until - self._clock()),
                'segment': deepcopy(owner.segment['metrics']), 'drain_state': owner.drain_state,
                'last_receipt': deepcopy(owner.last_receipt), 'error_code': owner.error,
                'test_only': True, 'field_accepted': False}

    def get(self, run_id):
        run_id = _uuid(run_id)
        with self._lock:
            owner = self._owners.get(run_id)
        if owner is None:
            return self._saved_owner_view(run_id)
        self._expire(owner)
        if self._clock() - owner.metrics_at >= 1:
            with self._lock:
                owner.metrics_at = self._clock()
                segment, writer = owner.segment, owner.writer
            if writer is not None:
                metrics = self._metrics(segment, writer.snapshot())
                with self._lock:
                    if owner.segment is segment:
                        segment['metrics'].update(metrics)
        return self._view(owner)

    def renew_lease(self, run_id, payload):
        _schema(payload, {'schema_version', 'source_epoch'})
        _uuid(payload['source_epoch'])
        owner = self._owner(run_id)
        self._expire(owner)
        with self._lock:
            _require(not owner.cancel.is_set() and payload['source_epoch'] == owner.payload['source_epoch'],
                     'live_identity_conflict', 409)
            owner.lease_until = self._clock() + 30
        return self._view(owner)

    def _expire(self, owner):
        if not owner.cancel.is_set() and self._clock() >= owner.lease_until:
            self._request_stop(owner, 'lease_expired')

    def _lease_watch(self):
        while not self._closing.wait(.1):
            with self._lock:
                owners = list(self._owners.values())
            for owner in owners:
                self._expire(owner)

    def submit_frame(self, run_id, payload):
        owner = self._owner(run_id)
        self._expire(owner)
        try:
            request = validate_request(payload)
        except LiveProtocolError:
            raise LiveRunError(422, 'invalid_live_request') from None
        digest = sha256_json(request)
        _require(owner.operation.acquire(blocking=False), 'live_busy', 429)
        try:
            with self._lock:
                _require(not owner.cancel.is_set() and owner.state == 'tracking', 'live_identity_conflict', 409)
                segment, writer = owner.segment, owner.writer
                identity = self._identity(owner)
                if request['run_id'] == owner.run_id and request['source_epoch'] != identity['source_epoch']:
                    self._request_stop(owner, 'source_changed', error='live_identity_conflict')
                    raise LiveRunError(409, 'live_identity_conflict')
                _require(all(request[name] == identity[name] for name in
                    ('run_id', 'segment_run_id', 'session_id', 'source_epoch', 'segment_revision')),
                    'live_identity_conflict', 409)
                if request['source_width'] * segment['manifest']['source_height'] != request['source_height'] * segment['manifest']['source_width']:
                    self._request_stop(owner, 'source_changed', error='live_identity_conflict')
                    raise LiveRunError(409, 'live_identity_conflict')
                pending = owner.pending
                if pending is not None:
                    if request['sequence'] == pending['request']['sequence']:
                        _require(digest == pending['digest'], 'live_request_conflict', 409)
                    else:
                        _require(pending['accepted'], 'live_busy', 429)
                        pending = None
            if pending is None:
                try:
                    result = owner.kernel.process(request)
                except LiveProtocolError as error:
                    code = error.code
                    if code in ('live_sequence_conflict', 'live_request_conflict', 'live_kernel_busy'):
                        raise LiveRunError(429 if code == 'live_kernel_busy' else 409, code) from None
                    self._request_stop(owner, 'inference_failed', error='live_worker_unavailable')
                    raise LiveRunError(409 if code in ('live_source_conflict', 'live_clock_nonmonotonic') else 503,
                                       code if code in ('live_source_conflict', 'live_clock_nonmonotonic') else 'live_worker_unavailable') from None
                pending = {'request': deepcopy(request), 'digest': digest, 'result': result, 'accepted': False}
                with self._lock:
                    _require(not owner.cancel.is_set() and owner.segment is segment, 'live_identity_conflict', 409)
                    owner.pending = pending
                    segment['processed'] += 1
            elif pending['accepted']:
                result = deepcopy(pending['result'])
                result['reattached'] = True
                return self._ack(owner, pending, result)
            record = self._record(owner, segment, request, pending['result'])
            data = canonical_json(record) + b'\n'
            _require(len(data) <= _RECORD and segment['ledger_bytes'] + len(data) <= _LEDGER,
                     'live_resource_limit', 503)
            frame = pending['result']['frame']
            _require(writer is not None, 'live_persistence_unavailable', 503)
            with self._lock:
                _require(not owner.cancel.is_set(), 'live_identity_conflict', 409)
                accepted = writer.submit_frame(UUID(identity['camera_id']), identity['session_id'],
                    frame['frame_id'], frame['timestamp'], frame['objects'], frame['tracking'], source_time=None, speed=None)
                if accepted:
                    pending['accepted'] = True  # Retry may NEVER enqueue this frame again.
            if not accepted:
                raise LiveRunError(503, 'live_persistence_unavailable')
            path = self._owned(self._directory(owner.run_id, identity['segment_run_id']) / 'accepted-frames.ndjson', regular=True)
            with path.open('ab') as handle:
                handle.write(data); handle.flush(); os.fsync(handle.fileno())
            segment['ledger_bytes'] += len(data)
            segment['rows'] += 1
            segment['first_sequence'] = segment['first_sequence'] or request['sequence']
            segment['last_sequence'] = request['sequence']
            segment['observed_start'] = segment['observed_start'] or frame['timestamp']
            segment['observed_end'] = frame['timestamp']
            segment['metrics']['accepted_frames'] = segment['rows']
            self._retain_evidence(owner, segment, request, pending['result'])
            with self._lock:
                owner.last_receipt = {name: pending['result'][name] for name in
                    ('sequence', 'request_sha256', 'input_sha256', 'frame_id')}
                owner.lease_until = self._clock() + 30
            return self._ack(owner, pending, pending['result'])
        except LiveRunError as error:
            if error.code == 'live_resource_limit':
                self._request_stop(owner, 'resource_limit', error=error.code)
            raise
        except Exception:
            self._request_stop(owner, 'persistence_failed', error='live_persistence_unavailable')
            raise LiveRunError(503, 'live_persistence_unavailable') from None
        finally:
            owner.operation.release()

    def _ack(self, owner, pending, result):
        request = {key: value for key, value in pending['request'].items() if key != 'image_jpeg_base64'}
        snapshot = owner.writer.snapshot()
        return {'request': deepcopy(request), 'result': deepcopy(result),
            'ingress': {'accepted': pending['accepted'], 'journal_pending': snapshot['pending']},
            'run': self._view(owner)}

    def _record(self, owner, segment, request, result):
        manifest = segment['manifest']
        available = max(0, 64 - len(segment['index']['candidates']))
        selected = [obj for obj in result['frame']['objects'] if obj['confirmed'] and
            obj.get('observed') is True and str(int(obj['track_id'].rsplit(':', 1)[1])) not in
            segment['index']['candidates'] and obj['box'][0] < obj['box'][2] and obj['box'][1] < obj['box'][3]][:available]
        return {'schema_version': 1, 'owner_run_id': owner.run_id,
            **{key: manifest[key] for key in ('segment_run_id', 'camera_id', 'session_id',
                'source_epoch', 'capture_origin', 'geometry_revision', 'geometry_sha256')},
            **{key: request[key] for key in ('sequence', 'input_sha256', 'browser_media_time',
                'source_width', 'source_height', 'width', 'height')},
            'request_sha256': result['request_sha256'], 'frame_id': result['frame_id'],
            'server_received_utc': result['server_received_utc'], 'clock_basis': 'server_receive_utc',
            **{key: result[key] for key in ('image_sha256', 'image_width', 'image_height')},
            'evidence_objects': [{'source_track_id': int(obj['track_id'].rsplit(':', 1)[1]),
                'bbox_normalized': deepcopy(obj['box']), 'confirmed': True, 'observed': True}
                for obj in selected]}

    def _retain_evidence(self, owner, segment, request, result):
        index, manifest = segment['index'], segment['manifest']
        frame = result['frame']
        candidates = [obj for obj in frame['objects'] if obj['confirmed'] and obj.get('observed') is True
            and obj['box'][0] < obj['box'][2] and obj['box'][1] < obj['box'][3]]
        if not candidates:
            return
        data, width, height = decode_jpeg(frame['image_jpeg_base64'])
        image_sha = hashlib.sha256(data).hexdigest()
        _require((width, height, image_sha) == (result['image_width'], result['image_height'],
                    result['image_sha256']), 'live_integrity_conflict', 409)
        for obj in candidates:
            source_id = int(obj['track_id'].rsplit(':', 1)[1])
            key = str(source_id)
            if key in index['candidates']:
                continue
            if len(index['candidates']) >= 64:
                index['capped'] = True
                continue
            additional = 0 if image_sha in index['images'] else len(data)
            if sum(index['images'].values()) + additional > 32 * 1024 * 1024:
                index['candidates'][key] = {'evidence': None, 'reason': 'byte_limit_reached'}
                index['capped'] = True
                continue
            evidence = {'version': 2, 'run_id': manifest['segment_run_id'],
                'camera_id': manifest['camera_id'], 'session_id': manifest['session_id'],
                'source_track_id': source_id, 'frame_id': result['frame_id'],
                'frame_timestamp_utc': result['server_received_utc'],
                'clock_basis': 'server_receive_utc', 'capture_origin': manifest['capture_origin'],
                'browser_media_time': request['browser_media_time'], 'source_epoch': manifest['source_epoch'],
                'geometry_revision': manifest['geometry_revision'], 'geometry_sha256': manifest['geometry_sha256'],
                'bbox_normalized': deepcopy(obj['box']), 'source_frame_width': request['width'],
                'source_frame_height': request['height'], 'image_sha256': image_sha,
                'image_bytes': len(data), 'image_width': width, 'image_height': height,
                'test_only': True, 'field_accepted': False}
            evidence['evidence_id'] = sha256_json(evidence)
            trial = deepcopy(index)
            trial['candidates'][key] = {'evidence': evidence, 'reason': None}
            trial['images'][image_sha] = len(data)
            _require(len(canonical_json(trial)) <= _INDEX, 'live_resource_limit', 503)
            directory = self._owned(self._directory(owner.run_id, manifest['segment_run_id']) / 'review-images')
            directory.mkdir(exist_ok=True)
            path = self._owned(directory / (image_sha + '.jpg'))
            if path.exists():
                with self._owned(path, regular=True).open('rb') as handle:
                    _require(handle.read(1024 * 1024 + 1) == data, 'live_integrity_conflict', 409)
            else:
                with path.open('xb') as handle:
                    handle.write(data); handle.flush(); os.fsync(handle.fileno())
            segment['index'] = index = trial

    def _metrics(self, segment, snapshot=None):
        manifest = segment['manifest']
        camera, sid = UUID(manifest['camera_id']), UUID(manifest['session_id'])
        values = {}
        with self._sessions() as db:
            row = db.get(AnalysisSession, sid)
            if row is not None:
                _require(row.camera_id == camera and row.model_version_id == UUID(manifest['model_id']),
                         'live_integrity_conflict', 409)
            values['durable_last_frame_id'] = row.last_frame_id if row is not None else None
            values['persisted_tracks'] = db.scalar(select(func.count()).select_from(VehicleTrack).where(
                VehicleTrack.camera_id == camera, VehicleTrack.session_id == sid)) or 0
            if manifest['geometry_revision']:
                for name, model in (('passages', PassageEvent), ('turns', TurningEvent)):
                    values[name] = db.scalar(select(func.count()).select_from(model).where(
                        model.camera_id == camera, model.session_id == sid)) or 0
                for turn in ('left', 'through', 'right'):
                    values[turn] = db.scalar(select(func.count()).select_from(TurningEvent).where(
                        TurningEvent.camera_id == camera, TurningEvent.session_id == sid,
                        TurningEvent.turn == turn)) or 0
            db.rollback()
        if snapshot is not None:
            values['journal_pending'] = snapshot['pending']
        return values

    def save_geometry(self, run_id, payload):
        _schema(payload, _GEOMETRY)
        _uuid(payload['operation_id']); _uuid(payload['source_epoch'])
        _dimensions(payload['source_width'], payload['source_height'])
        _require(type(payload['expected_segment_revision']) is int and payload['expected_segment_revision'] >= 0)
        try:
            configurations = (validate_counting(payload['counting_config']), validate_turning(payload['turning_config']))
        except (ValueError, TypeError, KeyError, OverflowError):
            raise LiveRunError(422, 'invalid_live_request') from None
        current = {**deepcopy(payload), 'counting_config': configurations[0], 'turning_config': configurations[1]}
        digest = sha256_json(current)
        owner = self._owner(run_id)
        self._expire(owner)
        with self._lock:
            previous = owner.geometry_operations.get(current['operation_id'])
            if previous is not None:
                _require(previous['sha256'] == digest, 'live_operation_conflict', 409)
                _require(previous['ack'] is not None, 'live_geometry_pending', 409)
                _require(owner.segment['manifest']['segment_run_id'] == previous['ack']['segment_run_id'],
                         'live_identity_conflict', 409)
                return {**deepcopy(previous['ack']), 'reattached': True}
            _require(not owner.cancel.is_set() and owner.state == 'tracking', 'live_identity_conflict', 409)
            _require(owner.pending is None or owner.pending['accepted'], 'live_busy', 429)
            old = owner.segment
            _require(payload['source_epoch'] == owner.payload['source_epoch'] and
                payload['expected_segment_revision'] == old['manifest']['geometry_revision'] and
                (payload['source_width'], payload['source_height']) ==
                (old['manifest']['source_width'], old['manifest']['source_height']), 'live_identity_conflict', 409)
            owner.state = 'applying_geometry'
            owner.geometry_operations[current['operation_id']] = {'sha256': digest, 'ack': None}
        # No state/ownership lock is held while an older frame finishes.
        acquired = owner.operation.acquire(timeout=20)
        try:
            _require(acquired and not owner.cancel.is_set(), 'live_geometry_pending', 409)
            with self._lock:
                _require(not owner.cancel.is_set(), 'live_identity_conflict', 409)
                # The older frame may have finished processing but failed enqueue
                # while geometry waited. Reconcile that exact receipt first;
                # never clear it or rewind the kernel's processed highwater.
                if owner.pending is not None and not owner.pending['accepted']:
                    owner.geometry_operations.pop(current['operation_id'], None)
                    owner.state = 'tracking'
                    raise LiveRunError(429, 'live_busy')
            self._persist_owner(owner)
            deadline = time.monotonic() + 30
            _require(self._drain_segment(owner, old, owner.writer, deadline, 'geometry_changed',
                allow_cancel=False), 'live_persistence_unavailable', 503)
            _require(not owner.cancel.is_set(), 'live_identity_conflict', 409)
            self._finalize(owner, old, 'completed', 'geometry_changed')
            after = old['last_sequence'] or old['manifest']['effective_after_sequence']
            segment = self._new_segment(owner.run_id, owner.payload,
                old['manifest']['geometry_revision'] + 1, after, configurations)
            writer = self._prepare_segment(owner, segment)
            with self._lock:
                owner.segment, owner.writer, owner.pending = segment, writer, None
            _require(not owner.cancel.is_set(), 'live_identity_conflict', 409)
            owner.kernel.reset(self._identity(owner))
            _require(not owner.cancel.is_set(), 'live_identity_conflict', 409)
            ack = {'schema_version': 1, 'operation_id': current['operation_id'], 'run_id': owner.run_id,
                'source_epoch': owner.payload['source_epoch'],
                'previous_segment_run_id': old['manifest']['segment_run_id'],
                **{name: segment['manifest'][name] for name in ('segment_run_id', 'camera_id', 'session_id',
                    'geometry_revision', 'geometry_sha256', 'geometry_effective_frame_id')},
                'effective_after_sequence': after, 'reattached': False}
            with self._lock:
                _require(not owner.cancel.is_set(), 'live_identity_conflict', 409)
                owner.geometry_operations[current['operation_id']]['ack'] = ack
            # Activation is not visible until the operation/manifest is durable.
            self._persist_owner(owner)
            with self._lock:
                _require(not owner.cancel.is_set(), 'live_identity_conflict', 409)
                owner.state = 'tracking'
            self._persist_owner(owner)
            return deepcopy(ack)
        except Exception as error:
            if not owner.cancel.is_set() and not (isinstance(error, LiveRunError) and error.code == 'live_busy'):
                self._request_stop(owner, 'geometry_failed', error='live_geometry_failed')
            if isinstance(error, LiveRunError):
                raise
            raise LiveRunError(503, 'live_geometry_failed') from None
        finally:
            if acquired:
                owner.operation.release()

    def stop(self, run_id, payload):
        _schema(payload, {'schema_version', 'operation_id', 'reason'})
        _uuid(payload['operation_id'])
        _require(payload['reason'] in ('user_stop', 'camera_lost', 'page_closed'))
        try:
            owner = self._owner(run_id)
        except LiveRunError as error:
            if error.status_code == 404:
                # Read-only reattachment after restart; never reactivate an old owner.
                saved = self._saved_owner(_uuid(run_id))
                previous = saved['stop_operations'].get(payload['operation_id'])
                _require(previous is None or previous == sha256_json(payload), 'live_operation_conflict', 409)
                return self._saved_owner_view(run_id)
            raise
        digest = sha256_json(payload)
        with self._lock:
            previous = owner.stop_operations.get(payload['operation_id'])
            _require(previous is None or previous == digest, 'live_operation_conflict', 409)
            owner.stop_operations[payload['operation_id']] = digest
        self._request_stop(owner, payload['reason'])
        return self._view(owner)

    def _request_stop(self, owner, reason, *, error=None):
        # Cancellation is the first instruction and does not wait for any lock.
        owner.cancel.set()
        with self._lock:
            if owner.state in _TERMINAL and owner.drain_state == 'drained':
                return
            owner.state = 'stopping'
            owner.stop_reason = reason
            if error is not None:
                owner.error = error
            if owner.stop_scheduled:
                return
            owner.stop_scheduled = True
        # The Stop caller never queues behind startup/frame/geometry/drain I/O.
        thread = threading.Thread(target=self._finish_stop, args=(owner, 30.0), daemon=True)
        thread.start()

    def _drain_segment(self, owner, segment, writer, deadline, reason, *, allow_cancel):
        if writer is None:
            return segment['rows'] == 0
        if segment['rows'] and not segment['ended']:
            while time.monotonic() < deadline:
                if not allow_cancel and owner.cancel.is_set():
                    return False
                if writer.end_session(segment['manifest']['session_id'], reason):
                    segment['ended'] = True
                    break
                time.sleep(min(.02, max(0, deadline - time.monotonic())))
        while time.monotonic() < deadline:
            if not allow_cancel and owner.cancel.is_set():
                return False
            snapshot = writer.snapshot()
            if snapshot['pending'] == 0 and (not segment['rows'] or segment['ended']):
                with self._sessions() as db:
                    row = db.get(AnalysisSession, UUID(segment['manifest']['session_id']))
                    if not segment['rows']:
                        valid = row is None
                    else:
                        valid = (row is not None and row.ended_at is not None and
                            str(row.camera_id) == segment['manifest']['camera_id'] and
                            str(row.model_version_id) == segment['manifest']['model_id'] and
                            row.last_frame_id == segment['rows'] and
                            format_utc(row.started_at) == segment['observed_start'])
                    db.rollback()
                if valid:
                    closed = writer.close(timeout=max(0, deadline - time.monotonic()))
                    if closed['completed'] and closed['ingress_pending'] == 0 and closed['journal_pending'] == 0:
                        segment['metrics'].update(self._metrics(segment, writer.snapshot()))
                        return True
            time.sleep(min(.02, max(0, deadline - time.monotonic())))
        return False

    def _finish_stop(self, owner, timeout):
        deadline = time.monotonic() + max(0, timeout)
        # A prior timed-out caller may still be finishing cleanup/publication.
        # Only this background worker waits; Stop admission/cancellation does not.
        # Keep the original budget so a retry cannot reset its drain deadline.
        if not owner.cleanup.acquire(timeout=max(0, deadline - time.monotonic())):
            return
        acquired = False
        try:
            with self._lock:
                if owner.state in _TERMINAL and owner.child_exited and owner.drain_state == 'drained':
                    return  # The preceding finisher already released this owner.
            if time.monotonic() >= deadline:
                return
            kernel = owner.kernel
            close = kernel.close(owner.stop_reason) if kernel is not None else {'completed': True}
            with self._lock:
                owner.child_exited = close['completed']
            owner.startup_done.wait(max(0, deadline - time.monotonic()))
            acquired = owner.operation.acquire(timeout=max(0, deadline - time.monotonic()))
            if acquired and owner.startup_done.is_set():
                segment, writer = owner.segment, owner.writer
                drained = self._drain_segment(owner, segment, writer, deadline,
                    owner.stop_reason, allow_cancel=True)
                if drained:
                    self._finalize(owner, segment, 'failed' if owner.error else 'stopped', owner.stop_reason)
                with self._lock:
                    owner.drain_state = 'drained' if drained else 'pending'
            else:
                with self._lock:
                    owner.drain_state = 'pending'
            with self._lock:
                completed = owner.child_exited and owner.drain_state == 'drained'
                owner.state = ('failed' if owner.error else 'expired' if owner.stop_reason == 'lease_expired'
                    else 'stopped') if completed else 'stopping'
            self._persist_owner(owner)
            if completed:
                self._slot.release('live', owner.run_id, drained=True, child_exited=True)
        except Exception:
            with self._lock:
                owner.state, owner.drain_state = 'failed', 'failed'
                owner.error = owner.error or 'live_persistence_unavailable'
            try:
                self._persist_owner(owner)
            except Exception:
                pass
        finally:
            if acquired:
                owner.operation.release()
            owner.cleanup.release()
            with self._lock:
                owner.stop_scheduled = False

    def close(self, *, timeout=30):
        _require(type(timeout) in (int, float) and math.isfinite(timeout) and timeout >= 0)
        self._closing.set()
        with self._lock:
            owners = list(self._owners.values())
        deadline = time.monotonic() + timeout
        # All cancellation flags are set before any one owner's blocking cleanup.
        for owner in owners:
            already_cancelled = owner.cancel.is_set()
            owner.cancel.set()
            if not already_cancelled:
                with self._lock:
                    owner.stop_reason = 'shutdown'
                    owner.state = 'stopping'
        threads = []
        for owner in owners:
            if owner.state not in _TERMINAL or owner.drain_state != 'drained':
                thread = threading.Thread(target=self._finish_stop,
                    args=(owner, max(0, deadline - time.monotonic())), daemon=True)
                thread.start(); threads.append(thread)
        for thread in threads:
            thread.join(max(0, deadline - time.monotonic()))
        with self._lock:
            child_exited = all(owner.child_exited for owner in owners)
            drained = all(owner.drain_state == 'drained' for owner in owners)
            failed = any(owner.drain_state == 'failed' for owner in owners)
        # A restored unresolved slot is deliberately not cleared by a new manager.
        restored = any(item[0] == 'live' and item[2] for item in self._slot.snapshot())
        return {'completed': child_exited and drained and not restored,
            'child_exited': child_exited and not restored,
            'drain_state': 'failed' if failed else 'drained' if drained and not restored else 'unknown' if restored else 'pending'}

    def _finalize(self, owner, segment, state, reason):
        if segment['finalized']:
            return
        manifest = segment['manifest']
        directory = self._directory(owner.run_id, manifest['segment_run_id'])
        ledger_path = self._owned(directory / 'accepted-frames.ndjson', regular=True)
        digest, total = hashlib.sha256(), 0
        with ledger_path.open('rb') as handle:
            for block in iter(lambda: handle.read(64 * 1024), b''):
                total += len(block)
                _require(total <= _LEDGER, 'live_resource_limit', 503)
                digest.update(block)
        _require(total == segment['ledger_bytes'], 'live_integrity_conflict', 409)
        source = {'schema_version': 1, 'owner_run_id': owner.run_id,
            'segment_run_id': manifest['segment_run_id'], 'capture_origin': manifest['capture_origin'],
            'source_epoch': manifest['source_epoch'], 'clock_basis': 'server_receive_utc',
            'geometry_sha256': manifest['geometry_sha256'], 'geometry_effective_frame_id': 1,
            'ledger': {'file': 'accepted-frames.ndjson', 'sha256': digest.hexdigest(), 'bytes': total,
                'rows': segment['rows'], 'first_frame_id': 1 if segment['rows'] else None,
                'last_frame_id': segment['rows'] or None, 'first_sequence': segment['first_sequence'],
                'last_sequence': segment['last_sequence']}}
        source_sha = _publish(self._owned(directory / 'source-manifest.json'), source, _CONTROL)
        evidence_sha = _publish(self._owned(directory / 'evidence-index.json'), segment['index'], _INDEX)
        metrics = segment['metrics']
        final = {'schema_version': 1, 'owner_run_id': owner.run_id,
            'segment_run_id': manifest['segment_run_id'], 'camera_id': manifest['camera_id'],
            'session_id': manifest['session_id'], 'state': state, 'drain_state': 'drained',
            'journal_pending': 0, 'session_closed': bool(segment['rows']),
            'last_accepted_frame_id': segment['rows'] or None,
            'pg_last_frame_id': metrics['durable_last_frame_id'],
            'processed_frames': segment['processed'], 'accepted_frames': segment['rows'],
            'rejected_frames': segment['processed'] - segment['rows'], 'persisted_tracks': metrics['persisted_tracks'],
            'persisted_passages': metrics['passages'], 'persisted_turns': metrics['turns'],
            'observed_start': segment['observed_start'], 'observed_end': segment['observed_end'],
            'source_manifest_sha256': source_sha, 'evidence_index_sha256': evidence_sha,
            'close_reason': reason, 'error_code': owner.error}
        _publish(self._owned(directory / 'final-status.json'), final, _CONTROL)
        segment['finalized'] = True

    def _catalog(self):
        """Bounded read-only namespace discovery, including unavailable segments."""
        result, candidates = {}, 0
        try:
            for owner_path in self._root.iterdir():
                _uuid(owner_path.name)
                self._owned(owner_path)
                _require(owner_path.is_dir(), 'live_integrity_conflict', 409)
                segments = self._owned(owner_path / 'segments')
                if not segments.exists():
                    continue
                for segment_path in segments.iterdir():
                    _uuid(segment_path.name)
                    self._owned(segment_path)
                    _require(segment_path.is_dir(), 'live_integrity_conflict', 409)
                    candidates += 1
                    _require(candidates <= 10000, 'live_catalog_too_large', 503)
                    _require(segment_path.name not in result, 'live_integrity_conflict', 409)
                    result[segment_path.name] = (owner_path.name, segment_path)
        except OSError:
            raise LiveRunError(503, 'live_storage_unavailable') from None
        return result

    def owns_segment(self, segment_run_id):
        return _uuid(segment_run_id) in self._catalog()

    def _saved_owner(self, run_id):
        directory = self._directory(_uuid(run_id))
        _require(directory.exists(), 'live_owner_unavailable', 404)
        value, _ = _read_json(self._owned(directory / 'owner.json', regular=True), _CONTROL)
        _require(value.get('schema_version') == 1 and value.get('run_id') == run_id and
            type(value.get('start_request')) is dict and value.get('start_sha256') ==
            sha256_json(value['start_request']), 'live_integrity_conflict', 409)
        _schema(value['start_request'], _START)
        _uuid(value['start_request']['operation_id']); _uuid(value['start_request']['source_epoch'])
        _uuid(value['segment_run_id'])
        _require(type(value.get('stop_operations')) is dict and
            type(value.get('geometry_operations')) is dict, 'live_integrity_conflict', 409)
        return value

    def _saved_owner_view(self, run_id):
        value = self._saved_owner(run_id)
        metrics = None
        drain = value['drain_state']
        error = value['error_code']
        state = value['state']
        if state not in _TERMINAL or not value.get('child_exited') or drain != 'drained':
            state, drain, error = 'failed', 'unknown', 'live_restart_recovery_required'
        else:
            closed = self._closed_data(value['segment_run_id'], eligible=False)
            metrics = self._closed_metrics(closed)
        return {'schema_version': 1, 'run_id': run_id,
            'start_operation_id': value['start_request']['operation_id'],
            'source_epoch': value['start_request']['source_epoch'],
            'capture_origin': value['start_request']['capture_origin'], 'state': state,
            'lease_seconds_remaining': 0, 'segment': metrics, 'drain_state': drain,
            'last_receipt': None, 'error_code': error, 'test_only': True, 'field_accepted': False}

    def _restore(self):
        # Persisted monotonic leases cannot authorize renewed capture after restart.
        count = 0
        for directory in self._root.iterdir():
            count += 1
            _require(count <= 10000, 'live_catalog_too_large', 503)
            owner_id = _uuid(directory.name)
            self._owned(directory)
            try:
                value = self._saved_owner(owner_id)
                start = value['start_request']
                _require(start['operation_id'] not in self._starts, 'live_integrity_conflict', 409)
                self._starts[start['operation_id']] = (value['start_sha256'], owner_id)
                _require(value['state'] in _TERMINAL and value['drain_state'] == 'drained' and
                    value.get('child_exited') is True, 'live_restart_recovery_required', 409)
                segments = self._owned(directory / 'segments')
                _require(segments.is_dir(), 'live_integrity_conflict', 409)
                for segment in segments.iterdir():
                    self._closed_data(_uuid(segment.name), eligible=False)
            except (LiveRunError, OSError, KeyError, TypeError, ValueError):
                self._slot.restore('live', owner_id)

    def _closed_data(self, segment_run_id, *, eligible=True):
        _uuid(segment_run_id)
        try:
            return self._load_closed_data(segment_run_id, eligible=eligible)
        except LiveRunError as error:
            if error.status_code == 422:
                raise LiveRunError(409, 'live_integrity_conflict') from None
            raise
        except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
            raise LiveRunError(409, 'live_integrity_conflict') from None

    def _load_closed_data(self, segment_run_id, *, eligible=True, entry=None):
        segment_run_id = _uuid(segment_run_id)
        entry = entry if entry is not None else self._catalog().get(segment_run_id)
        _require(entry is not None, 'live_segment_unavailable', 404)
        owner_id, directory = entry
        values, hashes = {}, {}
        for name, maximum in (('manifest', _CONTROL), ('geometry', _CONTROL),
                ('source-manifest', _CONTROL), ('final-status', _CONTROL), ('evidence-index', _INDEX)):
            values[name], hashes[name] = _read_json(self._owned(directory / (name + '.json'), regular=True), maximum)
        manifest, geometry, source, final, index = (values[name] for name in
            ('manifest', 'geometry', 'source-manifest', 'final-status', 'evidence-index'))
        _require(manifest.get('schema_version') == 2 and manifest.get('owner_run_id') == owner_id and
            manifest.get('segment_run_id') == segment_run_id and manifest.get('source_kind') == 'browser_live' and
            manifest.get('capture_origin') in ('browser_video', 'automated_fixture') and
            manifest.get('clock_basis') == 'server_receive_utc', 'live_integrity_conflict', 409)
        _require(set(manifest) == {'schema_version', 'owner_run_id', 'segment_run_id', 'source_kind',
            'capture_origin', 'camera_id', 'session_id', 'source_epoch', 'model_id', 'model_sha256',
            'geometry_revision', 'geometry_sha256', 'geometry_effective_frame_id', 'effective_after_sequence',
            'clock_basis', 'source_width', 'source_height', 'config_sha256'}, 'live_integrity_conflict', 409)
        for key in ('camera_id', 'session_id', 'source_epoch', 'model_id'):
            _uuid(manifest[key])
        for key in ('model_sha256', 'config_sha256'):
            _require(_hash(manifest[key]), 'live_integrity_conflict', 409)
        revision = manifest['geometry_revision']
        _require(type(revision) is int and revision >= 0 and
            type(manifest['effective_after_sequence']) is int and manifest['effective_after_sequence'] >= 0 and
            manifest['geometry_effective_frame_id'] == 1, 'live_integrity_conflict', 409)
        _dimensions(manifest['source_width'], manifest['source_height'])
        _require(geometry.get('schema_version') == 1 and geometry.get('geometry_revision') == revision and
            geometry.get('configured') is bool(revision) and
            (geometry.get('source_width'), geometry.get('source_height')) ==
            (manifest['source_width'], manifest['source_height']), 'live_integrity_conflict', 409)
        try:
            if revision:
                counted = counting_context(geometry['counting_context'])
                turned = turning_context(geometry['turning_context'])
                _require(counted == geometry['counting_context'] and len(counted['lines']) == 1 and
                    turned is not None and turned == geometry['turning_context'] and
                    manifest['geometry_sha256'] == hashes['geometry'], 'live_integrity_conflict', 409)
            else:
                _require(geometry['counting_context'] is None and geometry['turning_context'] is None and
                    manifest['geometry_sha256'] is None, 'live_integrity_conflict', 409)
        except (ValueError, KeyError, TypeError):
            raise LiveRunError(409, 'live_integrity_conflict') from None
        config_sha = sha256_json({'camera_id': manifest['camera_id'], 'model_id': manifest['model_id'],
            'model_sha256': manifest['model_sha256'], 'counting_context': geometry['counting_context'],
            'turning_context': geometry['turning_context']})
        _require(config_sha == manifest['config_sha256'], 'live_integrity_conflict', 409)
        _require(source.get('schema_version') == 1 and all(source.get(key) == manifest[key] for key in
            ('owner_run_id', 'segment_run_id', 'capture_origin', 'source_epoch', 'clock_basis',
             'geometry_sha256', 'geometry_effective_frame_id')) and
            final.get('schema_version') == 1 and all(final.get(key) == manifest[key] for key in
            ('owner_run_id', 'segment_run_id', 'camera_id', 'session_id')) and
            final.get('source_manifest_sha256') == hashes['source-manifest'] and
            final.get('evidence_index_sha256') == hashes['evidence-index'] and
            final.get('drain_state') == 'drained' and final.get('journal_pending') == 0,
            'live_integrity_conflict', 409)
        if eligible:
            _require(revision >= 1 and final.get('state') in ('completed', 'stopped') and
                final.get('error_code') is None and type(final.get('accepted_frames')) is int and
                final['accepted_frames'] > 0 and final.get('session_closed') is True,
                'live_segment_unavailable', 409)
        _require(all(type(final.get(name)) is int and 0 <= final[name] < 2**53 for name in
            ('processed_frames', 'accepted_frames', 'rejected_frames', 'persisted_tracks')) and
            final['processed_frames'] >= final['accepted_frames'] and
            final['rejected_frames'] == final['processed_frames'] - final['accepted_frames'] and
            final.get('state') in ('completed', 'stopped', 'failed') and
            (not revision or all(type(final.get(name)) is int and 0 <= final[name] < 2**53
                for name in ('persisted_passages', 'persisted_turns'))), 'live_integrity_conflict', 409)
        _require(index.get('schema_version') == 2 and index.get('run_id') == segment_run_id and
            index.get('camera_id') == manifest['camera_id'] and index.get('session_id') == manifest['session_id'] and
            type(index.get('candidates')) is dict and len(index['candidates']) <= 64 and
            type(index.get('images')) is dict and len(index['images']) <= 64 and
            type(index.get('capped')) is bool and all(_hash(key) and type(size) is int and
                0 < size <= 1024 * 1024 for key, size in index['images'].items()) and
            sum(index['images'].values()) <= 32 * 1024 * 1024, 'live_integrity_conflict', 409)
        wanted = set()
        for key, candidate in index['candidates'].items():
            _require(type(key) is str and key.isascii() and key.isdecimal() and
                key == str(int(key)) and 0 < int(key) < 2**63 and type(candidate) is dict,
                'live_integrity_conflict', 409)
            evidence = candidate.get('evidence')
            if evidence is not None:
                _require(type(evidence) is dict and type(evidence.get('frame_id')) is int,
                         'live_integrity_conflict', 409)
                wanted.add(evidence['frame_id'])
        rows, records = self._validate_ledger(directory, manifest, source, final, wanted)
        self._validate_evidence(directory, manifest, index, records)
        journal = self._owned(directory / 'journal.sqlite', regular=True)
        try:
            connection = sqlite3.connect('file:' + quote(journal.as_posix(), safe='/:') + '?mode=ro', uri=True, timeout=1)
            try:
                pending = connection.execute('SELECT COUNT(*) FROM track_outbox').fetchone()[0]
            finally:
                connection.close()
            _require(pending == 0, 'live_watermark_conflict', 409)
        except sqlite3.Error:
            raise LiveRunError(409, 'live_watermark_conflict') from None
        with self._sessions() as db:
            camera = db.get(Camera, UUID(manifest['camera_id']))
            model = db.get(ModelVersion, UUID(manifest['model_id']))
            row = db.get(AnalysisSession, UUID(manifest['session_id']))
            _require(camera is not None and model is not None and
                model.weights_sha256 == manifest['model_sha256'], 'live_integrity_conflict', 409)
            if rows:
                _require(row is not None and row.ended_at is not None and
                    str(row.camera_id) == manifest['camera_id'] and
                    str(row.model_version_id) == manifest['model_id'] and
                    row.last_frame_id == rows and final['pg_last_frame_id'] == rows and
                    final['session_closed'] is True and format_utc(row.started_at) == final['observed_start'],
                    'live_watermark_conflict', 409)
            else:
                _require(row is None and final.get('session_closed') is False and
                    final.get('pg_last_frame_id') is None, 'live_watermark_conflict', 409)
            if revision:
                line = geometry['counting_context']['lines'][0]
                turn = geometry['turning_context']
                stored_line = db.get(CountingLine, UUID(line['id']))
                stored_turn = db.get(TurningConfiguration, UUID(turn['configuration_id']))
                _require(stored_line is not None and stored_turn is not None and
                    str(stored_line.camera_id) == manifest['camera_id'] and
                    str(stored_turn.camera_id) == manifest['camera_id'] and
                    stored_line.config == line['config'] and stored_line.config_sha256 == line['config_sha256'] and
                    stored_turn.config == turn['config'] and stored_turn.config_sha256 == turn['config_sha256'],
                    'live_geometry_conflict', 409)
            db.rollback()
        actual = self._metrics({'manifest': manifest})
        _require(actual['persisted_tracks'] == final.get('persisted_tracks') and
            (not revision or (actual['passages'] == final.get('persisted_passages') and
                             actual['turns'] == final.get('persisted_turns'))),
            'live_watermark_conflict', 409)
        return {'manifest': manifest, 'geometry': geometry, 'source': source, 'final': final,
            'index': index, 'hashes': hashes, 'directory': directory}

    def _validate_ledger(self, directory, manifest, source, final, wanted):
        ledger = source.get('ledger')
        _require(type(ledger) is dict and ledger.get('file') == 'accepted-frames.ndjson' and
            _hash(ledger.get('sha256')), 'live_integrity_conflict', 409)
        digest, total, rows = hashlib.sha256(), 0, 0
        first_sequence = last_sequence = first_stamp = last_stamp = last_media = None
        records = {}
        path = self._owned(directory / 'accepted-frames.ndjson', regular=True)
        with path.open('rb') as handle:
            while True:
                line = handle.readline(_RECORD + 1)
                if not line:
                    break
                total += len(line)
                _require(len(line) <= _RECORD and total <= _LEDGER and line.endswith(b'\n'),
                         'live_integrity_conflict', 409)
                digest.update(line)
                try:
                    record = json.loads(line)
                    _require(type(record) is dict and canonical_json(record) + b'\n' == line,
                             'live_integrity_conflict', 409)
                    rows += 1
                    _require(record.get('schema_version') == 1 and record.get('frame_id') == rows and
                        all(record.get(key) == manifest[key] for key in ('owner_run_id', 'segment_run_id',
                            'camera_id', 'session_id', 'source_epoch', 'capture_origin', 'geometry_revision',
                            'geometry_sha256', 'clock_basis')) and
                        type(record.get('sequence')) is int and record['sequence'] ==
                            (last_sequence if last_sequence is not None else manifest['effective_after_sequence']) + 1 and
                        all(_hash(record.get(key)) for key in ('input_sha256', 'request_sha256', 'image_sha256')),
                        'live_integrity_conflict', 409)
                    _dimensions(record['source_width'], record['source_height'])
                    width, height = record['width'], record['height']
                    _require(type(width) is int and type(height) is int and 1 <= width <= 1280 and
                        1 <= height <= 1280 and width * height <= 1638400 and
                        record['source_width'] * height == record['source_height'] * width and
                        record['source_width'] * manifest['source_height'] ==
                            record['source_height'] * manifest['source_width'], 'live_integrity_conflict', 409)
                    stamp = parse_utc(record['server_received_utc'])
                    media = record['browser_media_time']
                    _require(format_utc(stamp) == record['server_received_utc'] and
                        (last_stamp is None or stamp > last_stamp) and type(media) in (int, float) and
                        math.isfinite(media) and media >= 0 and (last_media is None or media > last_media),
                        'live_integrity_conflict', 409)
                    objects = record.get('evidence_objects')
                    _require(type(objects) is list and len(objects) <= 64, 'live_integrity_conflict', 409)
                    seen = set()
                    for obj in objects:
                        _require(type(obj) is dict and set(obj) == {'source_track_id', 'bbox_normalized',
                            'confirmed', 'observed'}, 'live_integrity_conflict', 409)
                        identity, box = obj['source_track_id'], obj['bbox_normalized']
                        _require(type(identity) is int and 0 < identity < 2**63 and identity not in seen and
                            obj['confirmed'] is True and obj['observed'] is True and type(box) is list and
                            len(box) == 4 and all(type(n) in (int, float) and math.isfinite(n) and
                                0 <= n <= 1 for n in box) and box[0] < box[2] and box[1] < box[3],
                            'live_integrity_conflict', 409)
                        seen.add(identity)
                    if rows in wanted:
                        records[rows] = record
                    first_sequence = first_sequence or record['sequence']
                    last_sequence = record['sequence']
                    first_stamp = first_stamp or stamp
                    last_stamp, last_media = stamp, media
                except (ValueError, KeyError, TypeError, OverflowError, UnicodeError):
                    raise LiveRunError(409, 'live_integrity_conflict') from None
        _require(digest.hexdigest() == ledger['sha256'] and total == ledger.get('bytes') and
            rows == ledger.get('rows') == final.get('accepted_frames') and
            ledger.get('first_frame_id') == (1 if rows else None) and
            ledger.get('last_frame_id') == final.get('last_accepted_frame_id') == (rows or None) and
            ledger.get('first_sequence') == first_sequence and ledger.get('last_sequence') == last_sequence and
            final.get('observed_start') == (format_utc(first_stamp) if first_stamp else None) and
            final.get('observed_end') == (format_utc(last_stamp) if last_stamp else None),
            'live_integrity_conflict', 409)
        return rows, records

    def _validate_evidence(self, directory, manifest, index, records):
        seen_images = set()
        for key, candidate in index['candidates'].items():
            evidence = candidate.get('evidence')
            if evidence is None:
                _require(candidate.get('reason') in ('byte_limit_reached', 'image_invalid',
                    'metadata_limit_reached'), 'live_integrity_conflict', 409)
                continue
            payload = {key: item for key, item in evidence.items() if key != 'evidence_id'}
            _require(set(evidence) == {'version', 'run_id', 'camera_id', 'session_id', 'source_track_id',
                'frame_id', 'frame_timestamp_utc', 'clock_basis', 'capture_origin', 'browser_media_time',
                'source_epoch', 'geometry_revision', 'geometry_sha256', 'bbox_normalized',
                'source_frame_width', 'source_frame_height', 'image_sha256', 'image_bytes',
                'image_width', 'image_height', 'test_only', 'field_accepted', 'evidence_id'},
                'live_integrity_conflict', 409)
            record = records.get(evidence['frame_id'])
            _require(evidence.get('evidence_id') == sha256_json(payload) and evidence.get('version') == 2 and
                evidence.get('run_id') == manifest['segment_run_id'] and
                all(evidence.get(name) == manifest[name] for name in ('camera_id', 'session_id',
                    'capture_origin', 'source_epoch', 'geometry_revision', 'geometry_sha256', 'clock_basis')) and
                evidence.get('source_track_id') == int(key) and record is not None and
                evidence.get('frame_timestamp_utc') == record['server_received_utc'] and
                evidence.get('browser_media_time') == record['browser_media_time'] and
                (evidence.get('source_frame_width'), evidence.get('source_frame_height')) ==
                    (record['width'], record['height']) and
                all(evidence.get(name) == record[name] for name in ('image_sha256', 'image_width', 'image_height')) and
                evidence.get('test_only') is True and evidence.get('field_accepted') is False,
                'live_integrity_conflict', 409)
            matched = [obj for obj in record['evidence_objects'] if obj.get('source_track_id') == int(key) and
                obj.get('bbox_normalized') == evidence.get('bbox_normalized') and
                obj.get('confirmed') is True and obj.get('observed') is True]
            box = evidence.get('bbox_normalized')
            _require(len(matched) == 1 and type(box) is list and len(box) == 4 and
                all(type(n) in (int, float) and math.isfinite(n) and 0 <= n <= 1 for n in box) and
                box[0] < box[2] and box[1] < box[3], 'live_integrity_conflict', 409)
            image_sha = evidence['image_sha256']
            _require(evidence.get('image_bytes') == index['images'].get(image_sha), 'live_integrity_conflict', 409)
            path = self._owned(directory / 'review-images' / (image_sha + '.jpg'), regular=True)
            with path.open('rb') as handle:
                data = handle.read(1024 * 1024 + 1)
            _require(len(data) == evidence['image_bytes'] and hashlib.sha256(data).hexdigest() == image_sha,
                     'live_integrity_conflict', 409)
            # Pure header validation; no native decoder or image transformations.
            import base64
            _, width, height = decode_jpeg(base64.b64encode(data).decode('ascii'))
            _require((width, height) == (evidence['image_width'], evidence['image_height']),
                     'live_integrity_conflict', 409)
            seen_images.add(image_sha)
        _require(seen_images == set(index['images']), 'live_integrity_conflict', 409)

    def _closed_metrics(self, data):
        manifest, final = data['manifest'], data['final']
        return {'segment_run_id': manifest['segment_run_id'], 'camera_id': manifest['camera_id'],
            'session_id': manifest['session_id'], 'geometry_revision': manifest['geometry_revision'],
            'geometry_sha256': manifest['geometry_sha256'],
            'counts_state': 'configured' if manifest['geometry_revision'] else 'setup_required',
            'accepted_frames': final['accepted_frames'], 'journal_pending': 0,
            'durable_last_frame_id': final['pg_last_frame_id'], 'persisted_tracks': final['persisted_tracks'],
            **{key: None for key in ('passages', 'turns', 'left', 'through', 'right')},
            **self._metrics({'manifest': manifest})}

    def _binding(self, data):
        manifest, final, hashes = data['manifest'], data['final'], data['hashes']
        return {'version': 2, 'source_kind': 'browser_live', 'capture_origin': manifest['capture_origin'],
            'run_id': manifest['segment_run_id'], 'run_manifest_sha256': hashes['manifest'],
            'final_status_sha256': hashes['final-status'],
            **{key: manifest[key] for key in ('camera_id', 'session_id', 'model_id', 'model_sha256',
                'config_sha256', 'geometry_revision', 'geometry_sha256', 'geometry_effective_frame_id',
                'source_epoch', 'clock_basis')},
            'source_manifest_sha256': hashes['source-manifest'],
            **{key: final[key] for key in ('observed_start', 'observed_end', 'processed_frames',
                'accepted_frames', 'rejected_frames', 'persisted_passages', 'persisted_turns', 'state', 'drain_state')},
            'retention': None, 'test_only': True, 'field_accepted': False}

    def get_closed_segment(self, segment_run_id):
        return self._binding(self._closed_data(segment_run_id))

    def resolve_closed_segment(self, segment_run_id, manifest_sha256):
        _require(_hash(manifest_sha256), 'live_integrity_conflict', 409)
        binding = self.get_closed_segment(segment_run_id)
        _require(binding['run_manifest_sha256'] == manifest_sha256, 'live_integrity_conflict', 409)
        return binding

    def review_scope_closed(self, segment_run_id):
        binding = self.get_closed_segment(segment_run_id)
        return ReviewScope(frozenset({UUID(binding['camera_id'])}), frozenset({UUID(binding['session_id'])}))

    def list_closed_segments(self, limit=25, cursor=None):
        _require(type(limit) is int and 1 <= limit <= 100)
        if cursor is not None:
            try:
                _uuid(cursor)
            except LiveRunError:
                raise LiveRunError(422, 'invalid_live_cursor') from None
        catalog = self._catalog()
        if cursor is not None:
            _require(cursor in catalog, 'invalid_live_cursor', 422)
            try:
                self._load_closed_data(cursor, entry=catalog[cursor])
            except (LiveRunError, ValueError, KeyError, TypeError, OSError):
                raise LiveRunError(422, 'invalid_live_cursor') from None
        following = []
        for segment_id in sorted(catalog):
            if cursor is not None and segment_id <= cursor:
                continue
            try:
                binding = self._binding(self._load_closed_data(segment_id, entry=catalog[segment_id]))
            except LiveRunError as error:
                if error.status_code in (404, 409, 422):
                    continue
                raise
            except (ValueError, KeyError, TypeError, OSError):
                continue
            following.append(binding)
            if len(following) > limit:
                break
        page = following[:limit]
        return {'schema_version': 1, 'items': page,
            'next_cursor': page[-1]['run_id'] if len(following) > limit else None}

    def _track_evidence(self, data, track):
        index, manifest = data['index'], data['manifest']
        _require(str(track.camera_id) == manifest['camera_id'] and str(track.session_id) == manifest['session_id'],
                 'live_evidence_unavailable', 404)
        candidate = index['candidates'].get(str(track.source_track_id))
        if candidate is None:
            return None, 'candidate_limit_reached' if index['capped'] else 'no_confirmed_frame'
        evidence = deepcopy(candidate['evidence'])
        if evidence is None:
            return None, candidate['reason']
        evidence['image_url'] = (f"/api/prototype/live-segments/{manifest['segment_run_id']}/tracks/"
            f"{track.id}/evidence/{evidence['evidence_id']}.jpg")
        return evidence, None

    def closed_tracks(self, segment_run_id, limit=25, cursor=None):
        _require(type(limit) is int and 1 <= limit <= 100)
        data = self._closed_data(segment_run_id)
        manifest = data['manifest']
        scope = ReviewScope(frozenset({UUID(manifest['camera_id'])}), frozenset({UUID(manifest['session_id'])}))
        statement = select(VehicleTrack).where(VehicleTrack.camera_id.in_(scope.camera_ids),
            VehicleTrack.session_id.in_(scope.session_ids))
        if cursor is not None:
            statement = statement.where(VehicleTrack.id > UUID(_uuid(cursor)))
        with self._sessions() as db:
            rows = db.scalars(statement.order_by(VehicleTrack.id).limit(limit + 1)).all()
            items = []
            for track in rows[:limit]:
                history = get_review_history(db, track.id, scope, limit=1)
                evidence, reason = self._track_evidence(data, track)
                history['target'].update(evidence=evidence, evidence_unavailable_reason=reason)
                counts = {}
                for name, model in (('persisted_passages', PassageEvent), ('persisted_turns', TurningEvent)):
                    counts[name] = db.scalar(select(func.count()).select_from(model).where(
                        model.track_id == track.id, model.camera_id.in_(scope.camera_ids),
                        model.session_id.in_(scope.session_ids))) or 0
                items.append({'target': history['target'], 'current_review': history['current_review'],
                    'head_revision': history['head_revision'], **counts})
            next_cursor = str(rows[limit - 1].id) if len(rows) > limit else None
            db.rollback()
        return {'run_id': segment_run_id, 'session_id': manifest['session_id'], 'items': items,
            'next_cursor': next_cursor}

    def closed_evidence(self, segment_run_id, track_id, evidence_id):
        _require(_hash(evidence_id), 'live_evidence_unavailable', 404)
        data = self._closed_data(segment_run_id)
        manifest = data['manifest']
        with self._sessions() as db:
            track = db.get(VehicleTrack, UUID(_uuid(track_id)))
            _require(track is not None, 'live_evidence_unavailable', 404)
            evidence, _ = self._track_evidence(data, track)
            _require(evidence is not None and evidence['evidence_id'] == evidence_id,
                     'live_evidence_unavailable', 404)
            db.rollback()
        path = self._owned(data['directory'] / 'review-images' / (evidence['image_sha256'] + '.jpg'), regular=True)
        with path.open('rb') as handle:
            image = handle.read(1024 * 1024 + 1)
        _require(len(image) == evidence['image_bytes'] and hashlib.sha256(image).hexdigest() == evidence['image_sha256'],
                 'live_integrity_conflict', 409)
        return image

    def get_closed_summary(self, segment_run_id):
        data = self._closed_data(segment_run_id)
        manifest = data['manifest']
        camera, sid = UUID(manifest['camera_id']), UUID(manifest['session_id'])
        tracks = select(VehicleTrack.id).where(VehicleTrack.camera_id == camera,
            VehicleTrack.session_id == sid).cte('review_tracks')
        revisions = (select(OperatorReview.track_id, func.max(OperatorReview.review_revision).label('revision'))
            .join(tracks, tracks.c.id == OperatorReview.track_id)
            .group_by(OperatorReview.track_id).cte('review_revisions'))
        heads = (select(OperatorReview.track_id, OperatorReview.study_class)
            .join(revisions, (revisions.c.track_id == OperatorReview.track_id) &
                (revisions.c.revision == OperatorReview.review_revision)).cte('review_heads'))
        population = (select(func.count(tracks.c.id), func.count(heads.c.track_id))
            .select_from(tracks.outerjoin(heads, heads.c.track_id == tracks.c.id)))
        code = func.coalesce(heads.c.study_class, 'UNKNOWN')
        passages = (select(code, func.count()).select_from(PassageEvent)
            .outerjoin(heads, heads.c.track_id == PassageEvent.track_id)
            .where(PassageEvent.camera_id == camera, PassageEvent.session_id == sid).group_by(code))
        turns = (select(TurningEvent.turn, func.count()).where(TurningEvent.camera_id == camera,
            TurningEvent.session_id == sid).group_by(TurningEvent.turn))
        with self._sessions() as db:
            db.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'))
            with db.no_autoflush:
                total, reviewed = db.execute(population).one()
                class_rows = db.execute(passages).all()
                turn_rows = db.execute(turns).all()
        classes = dict.fromkeys(('LV', 'MV', 'HV', 'MC', 'UNKNOWN'), 0)
        turning = dict.fromkeys(('left', 'through', 'right'), 0)
        _require(type(total) is int and type(reviewed) is int and 0 <= reviewed <= total,
                 'live_persistence_unavailable', 503)
        for label, count in class_rows:
            _require(label in classes and type(count) is int and count >= 0, 'live_persistence_unavailable', 503)
            classes[label] = count
        for label, count in turn_rows:
            _require(label in turning and type(count) is int and count >= 0, 'live_persistence_unavailable', 503)
            turning[label] = count
        return {'schema_version': 1, 'run_id': segment_run_id, 'session_id': manifest['session_id'],
            'run_manifest_sha256': data['hashes']['manifest'], 'review_basis': 'current_operator_heads',
            'total_tracks': total, 'reviewed_tracks': reviewed, 'unreviewed_tracks': total - reviewed,
            'crossings': sum(classes.values()), 'turns': sum(turning.values()),
            **turning, 'crossing_classes': classes}
