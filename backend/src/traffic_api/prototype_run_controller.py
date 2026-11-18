"""Explicit private file runs; never imports the normal application or cameras."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from fractions import Fraction
import base64
import binascii
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import threading
import time
from typing import BinaryIO, Callable, Literal, Mapping, Protocol, TypedDict
from uuid import UUID, uuid4

from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError

from study_tools.contracts import canonical
from traffic_api.models import AnalysisSession, ModelVersion, OperatorReview, PassageEvent, TurningEvent, VehicleTrack
from traffic_api.operator_reviews import ReviewScope, get_review_history
from traffic_api.passage_engine import validate_context as validate_counting_context
from traffic_api.persistence import TrackWriter
from traffic_api.turning_engine import validate_context as validate_turning_context

TERMINAL = frozenset({'completed', 'stopped', 'failed', 'interrupted'})
_SHA = re.compile(r'[0-9a-f]{64}')
EVIDENCE_CANDIDATE_CAP = 64
EVIDENCE_IMAGE_BYTES = 1024 * 1024
EVIDENCE_TOTAL_BYTES = 32 * 1024 * 1024
EVIDENCE_INDEX_BYTES = 1024 * 1024
PROCESSING_IMAGE_BYTES = 1024 * 1024
PROCESSING_METADATA_BYTES = 64 * 1024
_EVIDENCE_REASONS = frozenset({'no_confirmed_frame', 'source_time_unavailable', 'image_invalid',
    'candidate_limit_reached', 'byte_limit_reached', 'metadata_limit_reached', 'integrity_conflict'})
TRACKING_LOG_BYTES = 128 * 1024 * 1024
TRACKING_LINE_BYTES = 2 * 1024 * 1024
TRACKING_FRAME_CAP = 512
TRACKING_OBJECT_CAP = 300
TRACKING_INDEX_BYTES = 4 * 1024 * 1024


class RecordedTimelineBinding(TypedDict):
    input_sha256: str
    metadata_sha256: str
    media_zero_pts: int
    time_base_num: int
    time_base_den: int
    width: int
    height: int
    method: Literal['retained_stream_start']


def _tracking_json(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('duplicate field')
            result[key] = value
        return result

    def invalid(value):
        raise ValueError('nonfinite constant')

    result = json.loads(raw, object_pairs_hook=pairs, parse_constant=invalid)
    _require(type(result) is dict, 'tracking_history_integrity_conflict', 409)
    return result


def _tracking_tag(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _tracking_frame(message, session_id, number, timeline):
    """Pure projection checks; never calls or mutates the running validator."""
    code = 'tracking_history_integrity_conflict'
    _require(message.get('session_id') == session_id and type(message.get('frame_id')) is int and
             message['frame_id'] == number and message.get('width') == timeline['width'] and
             message.get('height') == timeline['height'] and type(message.get('width')) is int and
             type(message.get('height')) is int, code, 409)
    for key in ('inference_ms', 'inference_fps'):
        value = message.get(key)
        _require(type(value) in (int, float) and math.isfinite(value) and value >= 0, code, 409)
    _require(not (message.get('speed') or {}).get('measurements'), code, 409)
    encoded = message.get('image_jpeg_base64')
    _require(type(encoded) is str and len(encoded) <= ((EVIDENCE_IMAGE_BYTES + 2) // 3) * 4, code, 409)
    jpeg = base64.b64decode(encoded, validate=True)
    _require(4 <= len(jpeg) <= EVIDENCE_IMAGE_BYTES and jpeg.startswith(b'\xff\xd8') and
             jpeg.endswith(b'\xff\xd9'), code, 409)
    tracking = message.get('tracking')
    _require(type(tracking) is dict and tracking.get('algorithm') in ('motion_v1', 'motion_v2') and
             type(tracking.get('min_hits')) is int and 2 <= tracking['min_hits'] <= 10 and
             type(tracking.get('max_lost_seconds')) in (int, float) and
             math.isfinite(tracking['max_lost_seconds']) and .1 <= tracking['max_lost_seconds'] <= 5,
             code, 409)
    ended = tracking.get('ended_ids')

    def identity(value):
        if type(value) is not str or len(value) > 128:
            return False
        prefix, separator, suffix = value.rpartition(':')
        return bool(separator and prefix == session_id and suffix.isascii() and suffix.isdecimal() and
                    0 < int(suffix) < 2**63)

    _require(type(ended) is list and len(ended) <= 512 and all(identity(value) for value in ended)
             and len(set(ended)) == len(ended), code, 409)
    objects = message.get('objects')
    _require(type(objects) is list, code, 409)
    _require(len(objects) <= TRACKING_OBJECT_CAP, 'tracking_history_too_large', 413)
    projected, identities = [], set()
    for obj in objects:
        _require(type(obj) is dict and identity(obj.get('track_id')) and obj['track_id'] not in identities
                 and obj['track_id'] not in ended and obj.get('label') in
                 ('person', 'bicycle', 'car', 'motorcycle', 'bus', 'truck') and
                 type(obj.get('confirmed')) is bool, code, 409)
        identities.add(obj['track_id'])
        confidence, box = obj.get('confidence'), obj.get('box')
        _require(type(confidence) in (int, float) and math.isfinite(confidence) and 0 <= confidence <= 1 and
                 type(box) is list and len(box) == 4 and all(type(value) in (int, float) and
                 math.isfinite(value) and 0 <= value <= 1 for value in box) and
                 box[0] <= box[2] and box[1] <= box[3], code, 409)
        hits, first = obj.get('track_hits'), obj.get('first_frame_id')
        _require(type(hits) is int and type(first) is int and 0 <= first <= number and
                 1 <= hits <= number - first + 1 and obj['confirmed'] == (hits >= tracking['min_hits']) and
                 _stamp(obj.get('first_seen_at')) <= _stamp(message.get('timestamp')), code, 409)
        row = {key: deepcopy(obj[key]) for key in ('track_id', 'label', 'confidence', 'box', 'confirmed')}
        if 'observed' in obj:
            _require(type(obj['observed']) is bool, code, 409)
            row['observed'] = obj['observed']
        projected.append(row)
    return {'frame_id': number, 'pts': message['source_time']['pts'],
            'width': message['width'], 'height': message['height'], 'objects': projected}


def _jpeg_dimensions(data):
    """Read bounded JPEG segment headers only; never decode or transform pixels."""
    if not 4 <= len(data) <= EVIDENCE_IMAGE_BYTES or not data.startswith(b'\xff\xd8') or not data.endswith(b'\xff\xd9'):
        raise ValueError('Invalid JPEG')
    position = 2
    while position < len(data):
        if data[position] != 255:
            raise ValueError('Invalid JPEG marker')
        while position < len(data) and data[position] == 255:
            position += 1
        if position >= len(data):
            break
        marker = data[position]
        position += 1
        if marker in (0, 0xDA, 0xD9):
            break
        if marker == 1 or 0xD0 <= marker <= 0xD8:
            continue
        if position + 2 > len(data):
            break
        length = int.from_bytes(data[position:position + 2], 'big')
        if length < 2 or position + length > len(data):
            raise ValueError('Invalid JPEG segment length')
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            if length < 8:
                raise ValueError('Invalid JPEG frame header')
            height = int.from_bytes(data[position + 3:position + 5], 'big')
            width = int.from_bytes(data[position + 5:position + 7], 'big')
            if not width or not height:
                raise ValueError('Invalid JPEG dimensions')
            return width, height
        position += length
    raise ValueError('JPEG dimensions unavailable')


class PrototypeRunError(ValueError):
    def __init__(self, status_code: int, code: str):
        super().__init__(code)
        self.status_code, self.code = status_code, code


def _require(ok, code='invalid_run_request', status=422):
    if not ok:
        raise PrototypeRunError(status, code)


def _uuid(value):
    _require(isinstance(value, str))
    try:
        result = UUID(value)
    except (ValueError, AttributeError):
        raise PrototypeRunError(422, 'invalid_run_request') from None
    _require(str(result) == value)
    return result


def _stamp(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError:
            raise PrototypeRunError(422, 'invalid_run_clock') from None
    _require(isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None,
             'invalid_run_clock')
    return value.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def _hash(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def _file_hash(path):
    result = hashlib.sha256()
    with Path(path).open('rb') as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b''):
            result.update(block)
    return result.hexdigest()


def _frame_clock(frame, item, pinned):
    """Check the actual file-clock contract, separately from speed completion.

    PresentationClock computes an exact rational native offset, then supplies
    float seconds to datetime.timedelta. Match that existing producer precision;
    never substitute decode UTC or speed's completion rounding convention.
    """
    try:
        clock = frame['source_time']
        anchor = clock['observation_anchor']
        pts, first = clock['pts'], anchor['anchor_pts']
        numerator, denominator = clock['time_base_num'], clock['time_base_den']
        valid = (type(pts) is int and type(first) is int and -(2**63) <= first <= pts < 2**63
            and type(numerator) is int and type(denominator) is int and
            0 < numerator < 2**63 and 0 < denominator < 2**63 and math.gcd(numerator, denominator) == 1
            and type(clock['epoch']) is str and clock['epoch'] == anchor['epoch']
            and anchor['schema_version'] == 1 and anchor['mapping_method'] == 'declared_offline_first_pts'
            and anchor['time_base_num'] == numerator and anchor['time_base_den'] == denominator
            and anchor['origin_kind'] == item.origin_kind and _stamp(anchor['anchor_utc']) == _stamp(item.origin))
        _require(valid, 'prototype_file_clock_mismatch', 503)
        base = Fraction(numerator, denominator)
        _require('time_base' not in clock or Fraction(clock['time_base']) == base,
                 'prototype_file_clock_mismatch', 503)
        if pinned is not None:
            _require(pinned['epoch'] == clock['epoch'] and pinned['anchor'] == anchor and
                pinned['time_base_num'] == numerator and pinned['time_base_den'] == denominator and
                pts > pinned['last_pts'], 'prototype_file_clock_mismatch', 503)
        seconds = float((pts - first) * base)
        _require(math.isfinite(seconds), 'prototype_file_clock_mismatch', 503)
        origin = datetime.fromisoformat(_stamp(item.origin).replace('Z', '+00:00'))
        expected = origin + timedelta(seconds=seconds)
        _require(_stamp(frame['timestamp']) == _stamp(expected), 'prototype_file_clock_mismatch', 503)
        return {'epoch': clock['epoch'], 'anchor': deepcopy(anchor), 'time_base_num': numerator,
                'time_base_den': denominator, 'last_pts': pts}
    except PrototypeRunError as error:
        if error.code == 'prototype_file_clock_mismatch':
            raise
        raise PrototypeRunError(503, 'prototype_file_clock_mismatch') from None
    except (KeyError, TypeError, ValueError, OverflowError, ZeroDivisionError):
        raise PrototypeRunError(503, 'prototype_file_clock_mismatch') from None


def _atomic(path, value):
    """Durable status publication with the scoped Windows sharing retry."""
    payload = canonical(value)
    temporary = path.with_name('.' + path.name + '.' + uuid4().hex + '.tmp')
    try:
        with temporary.open('xb') as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        deadline = time.monotonic() + .5
        while True:
            try:
                os.replace(temporary, path)
                break
            except OSError as error:
                if getattr(error, 'winerror', None) not in (5, 32, 33) or time.monotonic() >= deadline:
                    raise
                time.sleep(.01)
                if time.monotonic() >= deadline:
                    raise
    finally:
        temporary.unlink(missing_ok=True)


def _read(path):
    _require(path.is_file(), 'run_not_found', 404)
    _require(path.stat().st_size <= 4 * 1024 * 1024, 'run_storage_unavailable', 503)
    try:
        value = json.loads(path.read_bytes())
        if type(value) is not dict:
            raise ValueError('Expected stored object')
        return value
    except (OSError, ValueError, UnicodeError):
        raise PrototypeRunError(503, 'run_storage_unavailable') from None


@dataclass(frozen=True)
class OwnedRecording:
    """One verified open file; the HTTP response takes ownership and closes it."""
    stream: BinaryIO
    size: int
    sha256: str
    mtime: float


@dataclass(frozen=True)
class InputSpec:
    input_id: str
    label: str
    path: Path
    input_sha256: str
    model_id: str
    model_path: Path
    model_sha256: str
    origin: datetime
    origin_kind: Literal['test', 'recorded']
    frame_limit: int | None


@dataclass(frozen=True)
class RunConfig:
    schema_version: int
    camera_id: str
    counting_context: dict
    turning_context: dict
    config_sha256: str
    cpu_threads: int = 6
    input_size: int = 640
    inference_requests: int = 1


def run_config_sha256(*, camera_id, counting_context, turning_context,
                      cpu_threads=6, input_size=640, inference_requests=1):
    """Public canonical configuration identity for the trusted app assembly."""
    return _hash({'schema_version': 1, 'camera_id': str(_uuid(str(camera_id))),
        'counting_context': validate_counting_context(counting_context),
        'turning_context': validate_turning_context(turning_context),
        'cpu_threads': cpu_threads, 'input_size': input_size, 'inference_requests': inference_requests})


@dataclass(frozen=True)
class WorkerSpec:
    run_id: str
    session_id: str
    input: InputSpec
    config: RunConfig


@dataclass(frozen=True)
class WorkerCommand:
    argv: tuple[str, ...]
    cwd: Path
    env: Mapping[str, str]
    launch_receipt: Path


class WorkerExecutor(Protocol):
    def spawn(self, command: WorkerCommand) -> subprocess.Popen[str]: ...
    def request_stop(self, child) -> None: ...
    def wait(self, child, timeout_seconds: float) -> int | None: ...
    def kill(self, child) -> None: ...


class RetentionRecord(TypedDict):
    mode: Literal['retained_input_copy']
    sha256: str
    bytes: int
    duration_seconds: float | None
    duration_basis: Literal['measured_metadata', 'declared', 'unknown']
    manifest_sha256: str


@dataclass
class _Live:
    stop: threading.Event = field(default_factory=threading.Event)
    child: object = None
    thread: threading.Thread | None = None


class PrototypeRunController:
    def __init__(self, *, private_root: Path, session_factory,
                 inputs: Mapping[str, InputSpec], run_config: RunConfig,
                 command_factory: Callable[[WorkerSpec], WorkerCommand], executor: WorkerExecutor,
                 frame_validator, retention_adapter: Callable[[InputSpec, str, Path], RetentionRecord],
                 tracking_timeline_provider: Callable[[str], RecordedTimelineBinding | None] | None = None,
                 analysis_slot=None):
        self.private_root = Path(private_root).resolve()
        self.private_root.mkdir(parents=True, exist_ok=True)
        self._runs, self._operations = self.private_root / 'runs', self.private_root / 'operations'
        self._runs.mkdir(exist_ok=True)
        self._operations.mkdir(exist_ok=True)
        self._sessions, self._inputs = session_factory, dict(inputs)
        self._factory, self._executor = command_factory, executor
        self._validator, self._retain = frame_validator, retention_adapter
        self._lock, self._live, self._closing = threading.RLock(), {}, False
        self._tracking_timeline_provider = tracking_timeline_provider
        self._tracking_history_lock = threading.Lock()
        self._tracking_history_cache = None  # One fingerprint/serialized index, never JPEG history.
        self._analysis_slot = analysis_slot
        # Volatile, one controller-wide generation. Restart never reconstructs
        # processing playback from raw worker logs or archived review images.
        self._processing_run_id = None
        self._processing_session_id = None
        self._processing_frame = None
        self._processing_reason = 'not_retained'
        _require(isinstance(run_config, RunConfig) and type(run_config.schema_version) is int
                 and run_config.schema_version == 1, 'invalid_run_configuration')
        counting = validate_counting_context(run_config.counting_context)
        turning = validate_turning_context(run_config.turning_context)
        _require(counting['lines'] and turning is not None, 'configured_passage_and_turn_contexts_required')
        _require(all(type(value) is int for value in (run_config.cpu_threads, run_config.input_size, run_config.inference_requests))
                 and (run_config.cpu_threads, run_config.input_size, run_config.inference_requests) == (6, 640, 1),
                 'unsupported_prototype_CPU_configuration')
        expected = run_config_sha256(camera_id=run_config.camera_id, counting_context=counting,
            turning_context=turning, cpu_threads=run_config.cpu_threads, input_size=run_config.input_size,
            inference_requests=run_config.inference_requests)
        _require(run_config.config_sha256 == expected, 'run_configuration_digest_mismatch')
        self._config = RunConfig(1, str(_uuid(str(run_config.camera_id))), deepcopy(counting), deepcopy(turning),
                                 expected, run_config.cpu_threads, run_config.input_size, run_config.inference_requests)
        for key, item in self._inputs.items():
            _require(isinstance(item, InputSpec) and key == item.input_id and
                isinstance(key, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,80}', key), 'invalid_registered_input')
            _require(isinstance(item.label, str) and 1 <= len(item.label) <= 240 and item.label.isprintable(),
                     'invalid_registered_input')
            _uuid(str(item.model_id))
            _stamp(item.origin)
            _require(item.origin_kind in ('test', 'recorded') and
                (item.frame_limit is None or type(item.frame_limit) is int and item.frame_limit > 0),
                'invalid_registered_input')
            _require(_SHA.fullmatch(item.input_sha256) and _SHA.fullmatch(item.model_sha256), 'invalid_input_digest')
            for path in (item.path, item.model_path):
                self._owned(path)
        # A process restart does not restart inference or declare an old queue drained.
        for directory in self._runs.iterdir():
            if directory.is_dir() and (directory / 'status.json').is_file():
                value = _read(directory / 'status.json')
                if self._analysis_slot is not None and (value['state'] not in TERMINAL or
                        value.get('drain_state') != 'drained' or value.get('analysis_slot_state') == 'held' or
                        value.get('error_code') == 'owned_worker_stop_failed'):
                    self._analysis_slot.restore('file', str(_uuid(directory.name)))
                if value['state'] not in TERMINAL:
                    value.update(state='interrupted', drain_state='unknown', error_code='run_process_interrupted')
                    _atomic(directory / 'status.json', value)

    def _owned(self, path):
        result = Path(path).resolve()
        _require(result.is_relative_to(self.private_root), 'private_run_path_required', 503)
        return result

    def _directory(self, run_id):
        return self._runs / str(_uuid(run_id))

    def _status(self, run_id):
        return _read(self._directory(run_id) / 'status.json')

    def _update(self, run_id, **values):
        with self._lock:
            value = self._status(run_id)
            if value['state'] == 'stopping' and values.get('state') == 'running':
                values.pop('state')
            value.update(values)
            _atomic(self._directory(run_id) / 'status.json', value)
            return deepcopy(value)

    def catalog(self):
        return {'schema_version': 1, 'config_sha256': self._config.config_sha256,
            'inputs': [{'input_id': item.input_id, 'label': item.label, 'input_sha256': item.input_sha256,
                'model_id': str(item.model_id), 'model_sha256': item.model_sha256, 'origin': _stamp(item.origin),
                'origin_kind': item.origin_kind, 'frame_limit': item.frame_limit} for item in self._inputs.values()],
            'timezone': self._config.turning_context['config']['timezone_name']}

    def _check_database(self, item):
        with self._sessions() as db:
            data, port, name, role = db.execute(text(
                "select current_setting('data_directory'),current_setting('port'),current_database(),current_user")).one()
            _require(Path(data).resolve().is_relative_to(self.private_root) and port == '55437'
                and name == 'prototype_demo' and role == 'prototype_owner', 'prototype_database_identity_mismatch', 503)
            model = db.get(ModelVersion, _uuid(str(item.model_id)))
            _require(model is not None and model.weights_sha256 == item.model_sha256,
                     'prototype_model_identity_mismatch', 409)

    def start(self, payload):
        _require(type(payload) is dict and set(payload) == {'operation_id', 'input_id', 'expected_config_sha256'})
        operation = str(_uuid(payload['operation_id']))
        _require(isinstance(payload['input_id'], str) and payload['input_id'] in self._inputs, 'input_not_found', 404)
        _require(payload['expected_config_sha256'] == self._config.config_sha256, 'run_configuration_conflict', 409)
        request_hash = _hash(payload)
        with self._lock:
            _require(not self._closing, 'prototype_shutting_down', 503)
            op_path = self._operations / (operation + '.json')
            if op_path.exists():
                prior = _read(op_path)
                _require(prior['request_sha256'] == request_hash, 'run_operation_conflict', 409)
                return self.get_run(prior['run_id'])
            for directory in self._runs.iterdir():
                if not directory.is_dir():
                    continue
                prior = _read(directory / 'status.json')
                _require(prior['state'] in TERMINAL and prior['drain_state'] == 'drained', 'run_busy_or_undrained', 409)
            item = self._inputs[payload['input_id']]
            run_id, session_id = str(uuid4()), str(uuid4())
            if self._analysis_slot is None:
                return self._start_file(item, operation, request_hash, op_path, run_id, session_id)
            # Slot lock is held only inside acquire/release, never across this I/O.
            from traffic_api.live_frame_protocol import AnalysisBusy
            try:
                self._analysis_slot.acquire('file', run_id)
            except AnalysisBusy:
                raise PrototypeRunError(409, 'analysis_busy') from None
            try:
                return self._start_file(item, operation, request_hash, op_path, run_id, session_id)
            except BaseException:
                live = self._live.get(run_id)
                # A started thread may still spawn its child: only the executor's
                # normal close/drain path may release that ownership.
                if live is None or live.thread is None or live.thread.ident is None:
                    status = self._directory(run_id) / 'status.json'
                    try:
                        if status.is_file():
                            self._update(run_id, state='failed', drain_state='drained', journal_pending=0,
                                         error_code='prototype_prepare_failed')
                    finally:
                        self._analysis_slot.release('file', run_id, drained=True, child_exited=True)
                    if status.is_file():
                        self._update(run_id, analysis_slot_state='released')
                raise

    def _start_file(self, item, operation, request_hash, op_path, run_id, session_id):
        """Caller holds controller lock; all recorded setup semantics stay local."""
        _require(_file_hash(self._owned(item.path)) == item.input_sha256 and
            _file_hash(self._owned(item.model_path)) == item.model_sha256, 'registered_input_changed', 409)
        self._check_database(item)
        directory = self._directory(run_id)
        directory.mkdir(exist_ok=False)
        manifest = {'version': 1, 'run_id': run_id, 'session_id': session_id,
            'created_at': _stamp(datetime.now(timezone.utc)), 'operation_id': operation,
            'request_sha256': request_hash, 'camera_id': self._config.camera_id,
            'input_id': item.input_id, 'input_sha256': item.input_sha256, 'model_id': str(item.model_id),
            'model_sha256': item.model_sha256, 'origin': _stamp(item.origin), 'origin_kind': item.origin_kind,
            'frame_limit': item.frame_limit, 'config_sha256': self._config.config_sha256,
            'counting_context': self._config.counting_context, 'turning_context': self._config.turning_context}
        _atomic(directory / 'manifest.json', manifest)
        value = {key: manifest[key] for key in ('run_id', 'session_id', 'camera_id', 'input_id',
            'input_sha256', 'model_id', 'model_sha256', 'config_sha256', 'origin', 'origin_kind')}
        value.update(run_manifest_sha256=_file_hash(directory / 'manifest.json'), state='preparing',
            processed_frames=0, accepted_frames=0, rejected_frames=0, journal_pending=None,
            drain_state='pending', persisted_tracks=0, persisted_passages=0, persisted_turns=0,
            observed_start=None, observed_end=None, source_epoch=None, first_pts=None,
            time_base_num=None, time_base_den=None, retention=None, error_code=None,
            test_only=True, field_accepted=False)
        if self._analysis_slot is not None:
            value['analysis_slot_state'] = 'held'
        index = {'version': 1, 'run_id': run_id, 'camera_id': self._config.camera_id,
            'session_id': session_id, 'candidates': {}, 'images': {}, 'capped': False}
        _atomic(directory / 'review-evidence-index.json', index)
        value.update(review_evidence_limits=self._evidence_limits(index),
                     review_evidence_index_sha256=_file_hash(directory / 'review-evidence-index.json'))
        _atomic(directory / 'status.json', value)
        _atomic(op_path, {'run_id': run_id, 'request_sha256': request_hash})
        self._processing_run_id = run_id
        self._processing_session_id = session_id
        self._processing_frame = None
        self._processing_reason = 'awaiting_accepted_frame'
        live = _Live()
        self._live[run_id] = live
        live.thread = threading.Thread(target=self._execute, args=(run_id, item, live),
                                       name='prototype-file-' + run_id[:8], daemon=True)
        live.thread.start()
        return deepcopy(value)

    def get_run(self, run_id):
        with self._lock:
            return deepcopy(self._status(run_id))

    def _publish_processing_frame(self, run_id, item, frame):
        """Observe accepted data only; no I/O, revalidation state or PG queries."""
        image = None
        try:
            encoded = frame['image_jpeg_base64']
            _require(isinstance(encoded, str) and
                0 < len(encoded) <= 4 * ((PROCESSING_IMAGE_BYTES + 2) // 3), 'invalid_processing_image')
            decoded = base64.b64decode(encoded, validate=True)
            _require(0 < len(decoded) <= PROCESSING_IMAGE_BYTES, 'invalid_processing_image')
            width, height = _jpeg_dimensions(decoded)
            clock = frame['source_time']
            _require(item.origin_kind == 'test' and isinstance(clock, dict), 'invalid_processing_image')
            _require(isinstance(clock.get('epoch'), str) and 0 < len(clock['epoch']) <= 256 and
                type(clock.get('pts')) is int and -(2**63) <= clock['pts'] < 2**63 and
                all(type(clock.get(key)) is int and 0 < clock[key] < 2**63
                    for key in ('time_base_num', 'time_base_den')), 'invalid_processing_image')
            _require(type(frame['frame_id']) is int and frame['frame_id'] >= 0 and
                all(type(frame[key]) is int and frame[key] > 0 for key in ('width', 'height')),
                'invalid_processing_image')
            metadata = {'frame_id': frame['frame_id'], 'timestamp': _stamp(frame['timestamp']),
                'camera_id': self._config.camera_id, 'session_id': None,
                'utc_basis': 'declared_file_origin', 'origin_kind': 'test',
                'test_only': True, 'field_accepted': False,
                'source_time': {key: clock[key] for key in ('epoch', 'pts', 'time_base_num', 'time_base_den')},
                'source_frame_width': frame['width'], 'source_frame_height': frame['height'],
                'image_width': width, 'image_height': height,
                'image_sha256': hashlib.sha256(decoded).hexdigest(), 'image_bytes': len(decoded)}
            with self._lock:
                # An older child cannot replace a later run's accepted slot.
                if self._processing_run_id != run_id:
                    return
                metadata['session_id'] = self._processing_session_id
                _require(len(canonical(metadata)) <= PROCESSING_METADATA_BYTES, 'invalid_processing_image')
                image = {**metadata, 'image_jpeg_base64': encoded}
        except (ValueError, TypeError, KeyError, UnicodeError, binascii.Error):
            image = None
        with self._lock:
            if self._processing_run_id == run_id:
                self._processing_frame = image
                self._processing_reason = None if image is not None else 'image_invalid'

    def get_processing_frame(self, run_id):
        """Side-effect-free frame/status read; durable state is an independent cut."""
        with self._lock:
            status = deepcopy(self._status(run_id))
            selected = self._processing_run_id == run_id
            frame = deepcopy(self._processing_frame) if selected else None
            reason = self._processing_reason if selected else 'not_retained'
        # Release the preview lock before a possibly slow database round-trip.
        # _counts scopes every query by this positively resolved run/session.
        try:
            counts, watermark, closed = self._counts(run_id)
        except SQLAlchemyError:
            raise PrototypeRunError(503, 'prototype_database_unavailable') from None
        return {'schema_version': 1, 'run_id': run_id, 'session_id': status['session_id'],
            'state': status['state'], 'drain_state': status['drain_state'],
            'accepted_status': {key: status[key] for key in
                ('processed_frames', 'accepted_frames', 'rejected_frames', 'journal_pending')},
            'durable': {**counts, 'last_frame_id': watermark, 'session_closed': closed},
            'frame': frame, 'frame_unavailable_reason': reason}

    def list_runs(self, *, limit=25, cursor=None):
        _require(type(limit) is int and 1 <= limit <= 100)
        if cursor is not None:
            _uuid(cursor)
        with self._lock:
            rows = []
            for directory in self._runs.iterdir():
                if directory.is_dir():
                    manifest = _read(directory / 'manifest.json')
                    rows.append((manifest['created_at'], manifest['run_id']))
            rows.sort(reverse=True)
            if cursor:
                positions = [i for i, row in enumerate(rows) if row[1] == cursor]
                _require(bool(positions))
                rows = rows[positions[0] + 1:]
            page = rows[:limit]
            return {'items': [self._status(run_id) for _, run_id in page],
                    'next_cursor': page[-1][1] if len(rows) > limit and page else None}

    def stop(self, run_id):
        with self._lock:
            value = self._status(run_id)
            if value['state'] in TERMINAL:
                return deepcopy(value)
            live = self._live.get(run_id)
            _require(live is not None, 'run_process_unavailable', 409)
            live.stop.set()
            self._update(run_id, state='stopping')
            child = live.child
        if child is not None and child.poll() is None:
            self._executor.request_stop(child)
        return self.get_run(run_id)

    def review_scope(self, run_id):
        value = self.get_run(run_id)
        return ReviewScope(frozenset({_uuid(value['camera_id'])}), frozenset({_uuid(value['session_id'])}))

    def tracks(self, run_id, *, limit=25, cursor=None):
        _require(type(limit) is int and 1 <= limit <= 100)
        value = self.get_run(run_id)
        scope = self.review_scope(run_id)
        statement = select(VehicleTrack).where(VehicleTrack.camera_id.in_(scope.camera_ids),
                                               VehicleTrack.session_id.in_(scope.session_ids))
        if cursor is not None:
            statement = statement.where(VehicleTrack.id > _uuid(cursor))
        with self._sessions() as db:
            rows = db.scalars(statement.order_by(VehicleTrack.id).limit(limit + 1)).all()
            items = []
            for track in rows[:limit]:
                history = get_review_history(db, track.id, scope, limit=1)
                evidence, unavailable = self._target_evidence(run_id, track)
                history['target'].update(evidence=evidence, evidence_unavailable_reason=unavailable)
                counts = {}
                for name, model in (('persisted_passages', PassageEvent), ('persisted_turns', TurningEvent)):
                    counts[name] = db.scalar(select(func.count()).select_from(model).where(
                        model.track_id == track.id, model.camera_id.in_(scope.camera_ids), model.session_id.in_(scope.session_ids)))
                items.append({'target': history['target'], 'current_review': history['current_review'],
                              'head_revision': history['head_revision'], **counts})
            db.rollback()
        return {'run_id': run_id, 'session_id': value['session_id'], 'items': items,
                'next_cursor': str(rows[limit - 1].id) if len(rows) > limit else None}

    def _studio_path(self, path: Path, *, missing='recording_unavailable') -> Path:
        """Reject link/reparse traversal in every owned relative component."""
        try:
            relative = path.relative_to(self.private_root)
            current = self.private_root
            for part in relative.parts:
                current = current / part
                info = current.lstat()
                _require(not stat.S_ISLNK(info.st_mode) and not (
                    getattr(info, 'st_file_attributes', 0) & 0x400),
                    'recording_integrity_conflict', 409)
            _require(path.resolve() == path and path.is_relative_to(self.private_root),
                     'recording_integrity_conflict', 409)
            return path
        except FileNotFoundError:
            raise PrototypeRunError(404, missing) from None
        except ValueError:
            raise PrototypeRunError(409, 'recording_integrity_conflict') from None

    def _studio_run(self, run_id: str) -> tuple[Path, dict]:
        """Read-only terminal admission; never repairs or reconstructs artifacts."""
        _uuid(run_id)
        directory = self._studio_path(self._directory(run_id), missing='run_not_found')
        status_path = self._studio_path(directory / 'status.json', missing='run_not_found')
        manifest_path = self._studio_path(directory / 'manifest.json', missing='run_not_found')
        value, manifest = _read(status_path), _read(manifest_path)
        digest = value.get('run_manifest_sha256')
        identity = ('run_id', 'session_id', 'camera_id', 'input_id', 'input_sha256', 'model_id',
                    'model_sha256', 'config_sha256', 'origin', 'origin_kind')
        _require(isinstance(digest, str) and _SHA.fullmatch(digest) and
                 _file_hash(manifest_path) == digest and manifest.get('run_id') == run_id and
                 all(value.get(key) == manifest.get(key) for key in identity), 'run_manifest_conflict', 409)
        _uuid(value.get('camera_id'))
        _uuid(value.get('session_id'))
        _require(value.get('state') in ('completed', 'stopped') and value.get('drain_state') == 'drained'
                 and type(value.get('journal_pending')) is int and value['journal_pending'] == 0,
                 'run_not_terminal_drained', 409)
        return directory, value

    def open_recording(self, run_id: str) -> OwnedRecording:
        """Verify and return the very handle to be streamed; no later path reopen."""
        stream = None
        try:
            with self._lock:
                directory, value = self._studio_run(run_id)
                retained = value.get('retention')
                _require(type(retained) is dict, 'recording_unavailable', 404)
                manifest_path = self._studio_path(directory / 'retention-manifest.json')
                digest = retained.get('manifest_sha256')
                _require(isinstance(digest, str) and _SHA.fullmatch(digest) and
                         _file_hash(manifest_path) == digest, 'recording_integrity_conflict', 409)
                manifest = _read(manifest_path)
                size, sha = retained.get('bytes'), retained.get('sha256')
                _require(type(size) is int and size > 0 and isinstance(sha, str) and
                         _SHA.fullmatch(sha) and sha == value.get('input_sha256') and
                         retained.get('mode') == manifest.get('mode') == 'retained_input_copy' and
                         manifest.get('schema_version') == 1 and manifest.get('run_id') == run_id and
                         manifest.get('input_id') == value.get('input_id') and
                         manifest.get('input_sha256') == sha and type(manifest.get('bytes')) is int and
                         manifest['bytes'] == size and manifest.get('retained_file') == 'retained-input.mp4' and
                         manifest.get('origin') == value.get('origin') and
                         manifest.get('origin_kind') == value.get('origin_kind'),
                         'recording_integrity_conflict', 409)
                path = self._studio_path(directory / 'retained-input.mp4')
                before = path.lstat()
                _require(stat.S_ISREG(before.st_mode), 'recording_integrity_conflict', 409)
                stream = path.open('rb')
                opened = os.fstat(stream.fileno())
                self._studio_path(path)
                after_path = path.lstat()
                _require(stat.S_ISREG(opened.st_mode) and opened.st_size == size and
                         (before.st_dev, before.st_ino) == (opened.st_dev, opened.st_ino) ==
                         (after_path.st_dev, after_path.st_ino), 'recording_integrity_conflict', 409)
                actual = hashlib.sha256()
                for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                    actual.update(chunk)
                after = os.fstat(stream.fileno())
                _require(actual.hexdigest() == sha and after.st_size == size and
                         after.st_mtime_ns == opened.st_mtime_ns, 'recording_integrity_conflict', 409)
                stream.seek(0)
                result = OwnedRecording(stream, size, sha, opened.st_mtime)
                stream = None  # Ownership passes only after every check succeeds.
                return result
        except FileNotFoundError:
            raise PrototypeRunError(404, 'recording_unavailable') from None
        except OSError:
            raise PrototypeRunError(503, 'run_storage_unavailable') from None
        finally:
            if stream is not None:
                stream.close()

    def _tracking_file_info(self, path):
        """Sample change-time from a fresh handle, not path birth-time aliases.

        Root's guarded atomic-publication diagnostic found Windows path lstat
        ctime reporting birth time while fstat ctime reported change time. Keep
        ALL change-time fields for handle/cache comparisons; compare pathname
        snapshots to pathname snapshots and file identity across the views.
        This metadata-only open never reads or rescans the worker log.
        """
        path = self._studio_path(path, missing='tracking_history_unavailable')
        before = path.lstat()
        descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0))
        try:
            opened = os.fstat(descriptor)
            self._studio_path(path, missing='tracking_history_unavailable')
            after = path.lstat()
            _require(stat.S_ISREG(opened.st_mode) and stat.S_ISREG(before.st_mode) and
                     _tracking_tag(before) == _tracking_tag(after) and
                     _tracking_tag(before)[:4] == _tracking_tag(opened)[:4] and
                     _tracking_tag(os.fstat(descriptor)) == _tracking_tag(opened),
                     'tracking_history_integrity_conflict', 409)
            return opened
        finally:
            os.close(descriptor)

    def get_tracking_history(self, run_id: str) -> dict:
        """Automatically derive one bounded index from terminal accepted evidence."""
        _uuid(run_id)
        with self._tracking_history_lock:
            try:
                return self._get_tracking_history(run_id)
            except PrototypeRunError as error:
                if error.code == 'tracking_history_unavailable':
                    raise PrototypeRunError(409, error.code) from None
                if error.code.startswith('recording_') or error.code in (
                        'prototype_file_clock_mismatch', 'invalid_run_clock', 'invalid_run_request'):
                    raise PrototypeRunError(409, 'tracking_history_integrity_conflict') from None
                raise
            except OSError:
                raise PrototypeRunError(503, 'run_storage_unavailable') from None
            except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
                raise PrototypeRunError(409, 'tracking_history_integrity_conflict') from None

    def _get_tracking_history(self, run_id):
        conflict = 'tracking_history_integrity_conflict'
        unavailable = 'tracking_history_unavailable'
        with self._lock:
            directory, value = self._studio_run(run_id)
            final_sha = _file_hash(directory / 'status.json')
        count = value.get('accepted_frames')
        _require(type(count) is int and count > 0 and type(value.get('processed_frames')) is int and
                 value['processed_frames'] == count and type(value.get('rejected_frames')) is int and
                 value['rejected_frames'] == 0 and value.get('error_code') is None, unavailable, 409)
        _require(count <= TRACKING_FRAME_CAP, 'tracking_history_too_large', 413)
        item = self._inputs.get(value['input_id'])
        _require(item is not None and item.input_sha256 == value['input_sha256'] and
                 str(item.model_id) == value['model_id'] and item.model_sha256 == value['model_sha256'] and
                 _stamp(item.origin) == value['origin'] and item.origin_kind == value['origin_kind'], conflict, 409)
        _require(self._tracking_timeline_provider is not None, unavailable, 409)
        try:
            timeline = self._tracking_timeline_provider(value['input_sha256'])
        except Exception:
            raise PrototypeRunError(503, 'run_storage_unavailable') from None
        _require(timeline is not None, unavailable, 409)
        _require(type(timeline) is dict and set(timeline) == set(RecordedTimelineBinding.__annotations__) and
                 timeline['input_sha256'] == value['input_sha256'] and
                 type(timeline['metadata_sha256']) is str and _SHA.fullmatch(timeline['metadata_sha256']) and
                 timeline['method'] == 'retained_stream_start' and
                 type(timeline['media_zero_pts']) is int and -(2**63) <= timeline['media_zero_pts'] < 2**63 and
                 all(type(timeline[key]) is int and 0 < timeline[key] < 2**63
                     for key in ('time_base_num', 'time_base_den')) and
                 math.gcd(timeline['time_base_num'], timeline['time_base_den']) == 1 and
                 all(type(timeline[key]) is int and 1 <= timeline[key] <= 16384 for key in ('width', 'height')),
                 conflict, 409)
        timeline = deepcopy(timeline)
        recording = self.open_recording(run_id)
        try:
            retained_sha = recording.sha256
        finally:
            recording.stream.close()
        _require(retained_sha == timeline['input_sha256'], conflict, 409)
        with self._sessions() as db:
            with db.no_autoflush:
                session = db.get(AnalysisSession, _uuid(value['session_id']))
                model = db.get(ModelVersion, _uuid(value['model_id']))
                _require(session is not None and str(session.camera_id) == value['camera_id'] and
                         str(session.model_version_id) == value['model_id'] and session.ended_at is not None and
                         type(session.last_frame_id) is int and session.last_frame_id == count,
                         unavailable, 409)
                _require(model is not None and model.weights_sha256 == item.model_sha256, conflict, 409)
                started_at = _stamp(session.started_at)
        _require(started_at == value['observed_start'], conflict, 409)
        _require(_file_hash(item.model_path) == item.model_sha256, conflict, 409)
        log_path = self._studio_path(directory / 'worker.ndjson', missing=unavailable)
        ready_path = self._studio_path(directory / 'worker-ready.json', missing=unavailable)
        log_info, ready_info = self._tracking_file_info(log_path), self._tracking_file_info(ready_path)
        _require(stat.S_ISREG(log_info.st_mode) and stat.S_ISREG(ready_info.st_mode), conflict, 409)
        _require(0 < log_info.st_size <= TRACKING_LOG_BYTES, 'tracking_history_too_large', 413)
        _require(ready_info.st_size <= TRACKING_LINE_BYTES, 'tracking_history_too_large', 413)
        with ready_path.open('rb') as ready_handle:
            _require(_tracking_tag(os.fstat(ready_handle.fileno())) == _tracking_tag(ready_info), conflict, 409)
            ready_raw = ready_handle.read(TRACKING_LINE_BYTES + 1)
            _require(len(ready_raw) <= TRACKING_LINE_BYTES, 'tracking_history_too_large', 413)
            _require(_tracking_tag(os.fstat(ready_handle.fileno())) == _tracking_tag(ready_info) and
                     _tracking_tag(self._tracking_file_info(ready_path)) == _tracking_tag(ready_info), conflict, 409)
        ready = _tracking_json(ready_raw)
        _require(type(ready) is dict, conflict, 409)
        fingerprint = (run_id, value['session_id'], value['run_manifest_sha256'], final_sha,
                       retained_sha, canonical(timeline), _tracking_tag(log_info), _tracking_tag(ready_info),
                       hashlib.sha256(canonical(ready)).hexdigest())
        if self._tracking_history_cache is not None and self._tracking_history_cache[0] == fingerprint:
            return json.loads(self._tracking_history_cache[1])
        self._tracking_history_cache = None
        provenance = ready.get('time_provenance')
        properties = ready.get('runtime_properties')
        _require(ready.get('type') == 'ready' and ready.get('session_id') == value['session_id'] and
                 ready.get('model') == 'OTVision YoloFactory/YoloDetector' and
                 ready.get('tracker') == 'CPU motion tracker' and ready.get('runtime_backend') == 'openvino' and
                 ready.get('execution_provider') == 'OpenVINOCPU' and ready.get('device') == 'cpu' and
                 ready.get('requested_device') == 'cpu' and ready.get('fallback_reason') is None and
                 type(properties) is dict and type(properties.get('requested_threads')) is int and
                 properties['requested_threads'] == self._config.cpu_threads and
                 properties.get('precision') in (None, 'FP32') and
                 type(provenance) is dict and provenance.get('mode') == 'source_pts' and
                 provenance.get('origin_kind') == item.origin_kind and _stamp(provenance.get('origin')) == _stamp(item.origin),
                 conflict, 409)
        frames, clock_state, ready_seen, serialized_size = [], None, False, 0
        digest = hashlib.sha256()
        first_stamp = last_stamp = None
        with log_path.open('rb') as handle:
            _require(_tracking_tag(os.fstat(handle.fileno())) == _tracking_tag(log_info), conflict, 409)
            total_bytes = 0
            while True:
                line = handle.readline(TRACKING_LINE_BYTES + 1)
                if not line:
                    break
                total_bytes += len(line)
                _require(total_bytes <= TRACKING_LOG_BYTES and len(line) <= TRACKING_LINE_BYTES,
                         'tracking_history_too_large', 413)
                _require(line.endswith(b'\n'), conflict, 409)
                digest.update(line)
                message = _tracking_json(line)
                _require(message.get('session_id') == value['session_id'], conflict, 409)
                kind = message.get('type')
                if kind == 'ready':
                    _require(not ready_seen and not frames and canonical(message) == canonical(ready), conflict, 409)
                    ready_seen = True
                elif kind == 'status':
                    _require(ready_seen and set(message) <= {'type', 'session_id', 'study_classification', 'protocol'} and
                             all(type(message[key]) is dict for key in message if key not in ('type', 'session_id')),
                             conflict, 409)
                elif kind == 'frame':
                    _require(ready_seen and len(frames) < count, conflict, 409)
                    row = _tracking_frame(message, value['session_id'], len(frames) + 1, timeline)
                    clock = message.get('source_time')
                    _require(type(clock) is dict and type(clock.get('pts')) is int and
                             set(clock) <= {'epoch', 'pts', 'time_base', 'time_base_num', 'time_base_den',
                                            'relative_seconds', 'kind', 'observation_anchor'} and
                             type(clock.get('epoch')) is str and 1 <= len(clock['epoch']) <= 256 and
                             len(canonical(clock)) <= 2048 and
                             all(type(clock.get(key)) is int and clock[key] == timeline[key]
                                 for key in ('time_base_num', 'time_base_den')) and
                             type(clock.get('observation_anchor')) is dict and
                             set(clock['observation_anchor']) == {'schema_version', 'epoch', 'anchor_pts',
                                 'time_base_num', 'time_base_den', 'anchor_utc', 'origin_kind', 'mapping_method'} and
                             all(type(clock['observation_anchor'].get(key)) is int for key in
                                 ('schema_version', 'anchor_pts', 'time_base_num', 'time_base_den')), conflict, 409)
                    if 'relative_seconds' in clock:
                        relative = clock['relative_seconds']
                        _require(type(relative) in (int, float) and math.isfinite(relative) and relative >= 0,
                                 conflict, 409)
                    if 'time_base' in clock:
                        _require(type(clock['time_base']) is str and len(clock['time_base']) <= 64,
                                 conflict, 409)
                    clock_state = _frame_clock(message, item, clock_state)
                    _require(clock_state['epoch'] == value['source_epoch'], conflict, 409)
                    stamp = _stamp(message['timestamp'])
                    if first_stamp is None:
                        first_stamp = stamp
                        _require(clock['pts'] == clock['observation_anchor']['anchor_pts'] == value['first_pts'] and
                                 clock['pts'] >= timeline['media_zero_pts'] and started_at == stamp, conflict, 409)
                    last_stamp = stamp
                    serialized_size += len(canonical(row)) + 1
                    _require(serialized_size <= TRACKING_INDEX_BYTES, 'tracking_history_too_large', 413)
                    frames.append(row)
                else:
                    raise PrototypeRunError(409, conflict)
            _require(_tracking_tag(os.fstat(handle.fileno())) == _tracking_tag(log_info) and
                     _tracking_tag(self._tracking_file_info(log_path)) == _tracking_tag(log_info) and total_bytes == log_info.st_size,
                     conflict, 409)
        _require(ready_seen and len(frames) == count and clock_state is not None and
                 first_stamp == value['observed_start'] and last_stamp == value['observed_end'] and
                 value['time_base_num'] == timeline['time_base_num'] and
                 value['time_base_den'] == timeline['time_base_den'] and
                 _file_hash(directory / 'status.json') == final_sha and
                 _tracking_tag(self._tracking_file_info(ready_path)) == _tracking_tag(ready_info), conflict, 409)
        result = {'schema_version': 1, 'run_id': run_id, 'camera_id': value['camera_id'],
                  'session_id': value['session_id'], 'run_manifest_sha256': value['run_manifest_sha256'],
                  'final_status_sha256': final_sha, 'input_sha256': item.input_sha256,
                  'retained_sha256': retained_sha, 'raw_log_sha256': digest.hexdigest(),
                  'metadata_sha256': timeline['metadata_sha256'],
                  'admission_basis': 'terminal_zero_rejections_per_record_reconciliation',
                  'source_epoch': clock_state['epoch'], 'time_base_num': timeline['time_base_num'],
                  'time_base_den': timeline['time_base_den'], 'anchor_pts': value['first_pts'],
                  'media_zero_pts': timeline['media_zero_pts'],
                  'media_mapping_basis': 'hash_bound_retained_stream_origin', 'frames': frames}
        encoded = canonical(result)
        _require(len(encoded) <= TRACKING_INDEX_BYTES, 'tracking_history_too_large', 413)
        self._tracking_history_cache = (fingerprint, encoded)
        return json.loads(encoded)

    def get_review_summary(self, run_id: str) -> dict:
        with self._lock:
            _, value = self._studio_run(run_id)
        camera_id, session_id = _uuid(value['camera_id']), _uuid(value['session_id'])
        tracks = select(VehicleTrack.id).where(VehicleTrack.camera_id == camera_id,
                                               VehicleTrack.session_id == session_id).cte('review_tracks')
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
                    .where(PassageEvent.camera_id == camera_id, PassageEvent.session_id == session_id)
                    .group_by(code))
        turns = (select(TurningEvent.turn, func.count()).where(TurningEvent.camera_id == camera_id,
                 TurningEvent.session_id == session_id).group_by(TurningEvent.turn))
        with self._sessions() as db:
            # Fresh transaction only: no locks, writes, flushes or history-reader composition.
            db.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'))
            with db.no_autoflush:
                total, reviewed = db.execute(population).one()
                class_rows = db.execute(passages).all()
                turn_rows = db.execute(turns).all()
        classes = dict.fromkeys(('LV', 'MV', 'HV', 'MC', 'UNKNOWN'), 0)
        turning = dict.fromkeys(('left', 'through', 'right'), 0)
        _require(type(total) is int and type(reviewed) is int and 0 <= reviewed <= total,
                 'run_storage_unavailable', 503)
        for label, count in class_rows:
            _require(label in classes and type(count) is int and count >= 0, 'run_storage_unavailable', 503)
            classes[label] = count
        for label, count in turn_rows:
            _require(label in turning and type(count) is int and count >= 0, 'run_storage_unavailable', 503)
            turning[label] = count
        return {'schema_version': 1, 'run_id': run_id, 'session_id': value['session_id'],
                'run_manifest_sha256': value['run_manifest_sha256'], 'review_basis': 'current_operator_heads',
                'total_tracks': total, 'reviewed_tracks': reviewed, 'unreviewed_tracks': total - reviewed,
                'crossings': sum(classes.values()), 'turns': sum(turning.values()),
                **turning, 'crossing_classes': classes}

    def resolve_run(self, run_id: str, manifest_sha256: str) -> dict:
        _require(isinstance(manifest_sha256, str) and _SHA.fullmatch(manifest_sha256), 'run_manifest_conflict', 409)
        with self._lock:
            directory = self._directory(run_id)
            value = self._status(run_id)
            manifest = _read(directory / 'manifest.json')
            _require(_file_hash(directory / 'manifest.json') == manifest_sha256 == value['run_manifest_sha256'],
                     'run_manifest_conflict', 409)
            identity = ('run_id', 'session_id', 'camera_id', 'input_id', 'input_sha256', 'model_id',
                        'model_sha256', 'config_sha256', 'origin', 'origin_kind')
            _require(manifest.get('run_id') == run_id and all(value.get(key) == manifest.get(key) for key in identity),
                     'run_manifest_conflict', 409)
            _require(value['state'] in ('completed', 'stopped') and value['drain_state'] == 'drained'
                     and value['journal_pending'] == 0, 'run_not_terminal_drained', 409)
            self._evidence_index(run_id)
            keys = ('run_id', 'run_manifest_sha256', 'camera_id', 'session_id', 'input_id', 'input_sha256',
                'model_id', 'model_sha256', 'config_sha256', 'origin', 'origin_kind', 'source_epoch',
                'first_pts', 'time_base_num', 'time_base_den', 'observed_start', 'observed_end',
                'processed_frames', 'accepted_frames', 'rejected_frames', 'persisted_passages',
                'persisted_turns', 'state', 'drain_state', 'retention', 'test_only', 'field_accepted')
            return deepcopy({'version': 1, 'final_status_sha256': _file_hash(directory / 'status.json'),
                             **{key: value[key] for key in keys}})

    @staticmethod
    def _evidence_limits(index):
        return {'candidate_cap': EVIDENCE_CANDIDATE_CAP, 'image_byte_cap': EVIDENCE_IMAGE_BYTES,
            'total_byte_cap': EVIDENCE_TOTAL_BYTES, 'index_byte_cap': EVIDENCE_INDEX_BYTES,
            'retained_targets': sum(item['evidence'] is not None for item in index['candidates'].values()),
            'retained_unique_bytes': sum(index['images'].values()), 'capped': index['capped']}

    def _evidence_index(self, run_id):
        status = self._status(run_id)
        path = self._directory(run_id) / 'review-evidence-index.json'
        _require(path.is_file() and path.stat().st_size <= EVIDENCE_INDEX_BYTES,
                 'review_evidence_integrity_conflict', 409)
        index = _read(path)
        _require(index.get('version') == 1 and index.get('run_id') == run_id and
            index.get('camera_id') == status['camera_id'] and index.get('session_id') == status['session_id'] and
            type(index.get('candidates')) is dict and type(index.get('images')) is dict and
            type(index.get('capped')) is bool and len(index['candidates']) <= EVIDENCE_CANDIDATE_CAP,
            'review_evidence_integrity_conflict', 409)
        _require(all(isinstance(key, str) and _SHA.fullmatch(key) and type(size) is int and
            0 < size <= EVIDENCE_IMAGE_BYTES for key, size in index['images'].items()) and
            sum(index['images'].values()) <= EVIDENCE_TOTAL_BYTES,
            'review_evidence_integrity_conflict', 409)
        for key, entry in index['candidates'].items():
            _require(isinstance(key, str) and key.isascii() and key.isdecimal() and
                0 < int(key) < 2**63 and str(int(key)) == key and type(entry) is dict and
                set(entry) == {'evidence', 'reason'} and
                (entry['evidence'] is None and isinstance(entry['reason'], str) and entry['reason'] in _EVIDENCE_REASONS or
                 type(entry['evidence']) is dict and entry['reason'] is None),
                'review_evidence_integrity_conflict', 409)
        _require(status.get('review_evidence_index_sha256') == _file_hash(path) and
            _hash(index) == _file_hash(path), 'review_evidence_integrity_conflict', 409)
        return index

    def _publish_evidence(self, run_id, index):
        _require(len(canonical(index)) <= EVIDENCE_INDEX_BYTES, 'review_evidence_metadata_limit', 503)
        path = self._directory(run_id) / 'review-evidence-index.json'
        _atomic(path, index)
        self._update(run_id, review_evidence_limits=self._evidence_limits(index),
                     review_evidence_index_sha256=_file_hash(path))

    def _retain_review_frame(self, run_id, item, frame, raw_message):
        """Actual raw observed flag + same validated confirmed identity/box only."""
        status = self.get_run(run_id)
        sid = status['session_id']
        raw_objects = raw_message.get('objects', [])
        candidates = {}
        for obj in frame['objects']:
            if obj.get('confirmed') is not True:
                continue
            identity = obj['track_id']
            if not isinstance(identity, str) or not identity.startswith(sid + ':'):
                continue
            suffix = identity[len(sid) + 1:]
            if not suffix.isascii() or not suffix.isdecimal() or not 0 < int(suffix) < 2**63:
                continue
            source_id = int(suffix)
            if identity != sid + ':' + str(source_id):
                continue
            matched = [raw for raw in raw_objects if isinstance(raw, dict) and raw.get('track_id') == identity
                and raw.get('observed') is True and raw.get('box') == obj['box']]
            if len(matched) == 1:
                candidates[source_id] = obj
        if not candidates:
            return
        with self._lock:
            index = self._evidence_index(run_id)
            original = canonical(index)
            decoded = None
            image_reason = None
            for source_id, obj in sorted(candidates.items()):
                key = str(source_id)
                if key not in index['candidates']:
                    if len(index['candidates']) >= EVIDENCE_CANDIDATE_CAP:
                        index['capped'] = True
                        continue
                    index['candidates'][key] = {'evidence': None, 'reason': 'image_invalid'}
                entry = index['candidates'][key]
                if entry['evidence'] is not None:
                    continue
                clock = frame.get('source_time') or {}
                if not (isinstance(clock.get('epoch'), str) and 0 < len(clock['epoch']) <= 256 and
                        type(clock.get('pts')) is int and -(2**63) <= clock['pts'] < 2**63 and
                        all(type(clock.get(name)) is int and 0 < clock[name] < 2**63
                            for name in ('time_base_num', 'time_base_den')) and
                        math.gcd(clock['time_base_num'], clock['time_base_den']) == 1):
                    entry['reason'] = 'source_time_unavailable'
                    continue
                box = obj['box']
                if not (isinstance(box, list) and len(box) == 4 and
                        all(type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 1 for value in box) and
                        box[0] < box[2] and box[1] < box[3]):
                    entry['reason'] = 'image_invalid'
                    continue
                if decoded is None and image_reason is None:
                    try:
                        data = base64.b64decode(frame['image_jpeg_base64'], validate=True)
                        if len(data) > EVIDENCE_IMAGE_BYTES:
                            image_reason, index['capped'] = 'byte_limit_reached', True
                        else:
                            width, height = _jpeg_dimensions(data)
                            decoded = (data, hashlib.sha256(data).hexdigest(), width, height)
                    except (ValueError, binascii.Error, KeyError, TypeError):
                        image_reason = 'image_invalid'
                if image_reason:
                    entry['reason'] = image_reason
                    continue
                data, image_hash, width, height = decoded
                additional = 0 if image_hash in index['images'] else len(data)
                if sum(index['images'].values()) + additional > EVIDENCE_TOTAL_BYTES:
                    entry['reason'], index['capped'] = 'byte_limit_reached', True
                    continue
                metadata = {'version': 1, 'run_id': run_id, 'camera_id': status['camera_id'], 'session_id': sid,
                    'source_track_id': source_id, 'frame_id': frame['frame_id'],
                    'frame_timestamp_utc': _stamp(frame['timestamp']), 'utc_basis': 'declared_file_origin',
                    'origin_kind': item.origin_kind,
                    'source_time': {name: clock[name] for name in ('epoch', 'pts', 'time_base_num', 'time_base_den')},
                    'bbox_normalized': list(box), 'source_frame_width': frame['width'], 'source_frame_height': frame['height'],
                    'image_sha256': image_hash, 'image_bytes': len(data), 'image_width': width, 'image_height': height,
                    'test_only': True, 'field_accepted': False}
                metadata['evidence_id'] = _hash(metadata)
                trial = deepcopy(index)
                trial['candidates'][key] = {'evidence': metadata, 'reason': None}
                trial['images'][image_hash] = len(data)
                if len(canonical(trial)) > EVIDENCE_INDEX_BYTES:
                    entry['reason'], index['capped'] = 'metadata_limit_reached', True
                    continue
                image_dir = self._owned(self._directory(run_id) / 'review-images')
                image_dir.mkdir(exist_ok=True)
                path = self._owned(image_dir / (image_hash + '.jpg'))
                if path.exists():
                    if path.stat().st_size != len(data) or _file_hash(path) != image_hash:
                        entry['reason'] = 'integrity_conflict'
                        continue
                else:
                    with path.open('xb') as handle:
                        handle.write(data)
                        handle.flush()
                        os.fsync(handle.fileno())
                index = trial
            if canonical(index) != original:
                self._publish_evidence(run_id, index)

    def _target_evidence(self, run_id, track):
        try:
            with self._lock:
                index = self._evidence_index(run_id)
                _require(str(track.camera_id) == index['camera_id'] and str(track.session_id) == index['session_id'],
                         'review_evidence_not_found', 404)
                entry = index['candidates'].get(str(track.source_track_id))
                if entry is None:
                    return None, 'candidate_limit_reached' if len(index['candidates']) >= EVIDENCE_CANDIDATE_CAP else 'no_confirmed_frame'
                if entry.get('evidence') is None:
                    reason = entry.get('reason')
                    return None, reason if reason in _EVIDENCE_REASONS else 'integrity_conflict'
                evidence = deepcopy(entry['evidence'])
                wanted = {key: value for key, value in evidence.items() if key != 'evidence_id'}
                _require(evidence.get('evidence_id') == _hash(wanted) and evidence.get('run_id') == run_id and
                    evidence.get('camera_id') == str(track.camera_id) and evidence.get('session_id') == str(track.session_id)
                    and evidence.get('source_track_id') == track.source_track_id and
                    evidence.get('image_bytes') == index['images'].get(evidence.get('image_sha256')),
                    'review_evidence_integrity_conflict', 409)
                evidence['image_url'] = (f"/api/prototype/runs/{run_id}/tracks/{track.id}/evidence/{evidence['evidence_id']}.jpg")
                return evidence, None
        except PrototypeRunError as error:
            if error.status_code == 409:
                return None, 'integrity_conflict'
            raise

    def evidence_image(self, run_id, track_id, evidence_id):
        _require(isinstance(evidence_id, str) and _SHA.fullmatch(evidence_id), 'review_evidence_not_found', 404)
        scope = self.review_scope(run_id)
        with self._sessions() as db:
            track = db.scalar(select(VehicleTrack).where(VehicleTrack.id == _uuid(track_id),
                VehicleTrack.camera_id.in_(scope.camera_ids), VehicleTrack.session_id.in_(scope.session_ids)))
            _require(track is not None, 'review_evidence_not_found', 404)
            evidence, reason = self._target_evidence(run_id, track)
        _require(reason != 'integrity_conflict', 'review_evidence_integrity_conflict', 409)
        _require(evidence is not None and evidence['evidence_id'] == evidence_id, 'review_evidence_not_found', 404)
        image_hash, size = evidence['image_sha256'], evidence['image_bytes']
        _require(isinstance(image_hash, str) and _SHA.fullmatch(image_hash) and type(size) is int and
            0 < size <= EVIDENCE_IMAGE_BYTES, 'review_evidence_integrity_conflict', 409)
        path = self._owned(self._directory(run_id) / 'review-images' / (image_hash + '.jpg'))
        try:
            with path.open('rb') as handle:
                data = handle.read(EVIDENCE_IMAGE_BYTES + 1)
        except FileNotFoundError:
            raise PrototypeRunError(409, 'review_evidence_integrity_conflict') from None
        _require(len(data) == size and hashlib.sha256(data).hexdigest() == image_hash,
                 'review_evidence_integrity_conflict', 409)
        return data

    def _validate_command(self, command, spec):
        _require(isinstance(command, WorkerCommand), 'invalid_trusted_worker_command', 503)
        project = self.private_root / 'verify/project'
        prefix = (str(project / '.toolchain/python/cpython-3.12-windows-x86_64-none/python.exe'),
            '-I', '-S', str(self.private_root / 'private_bootstrap.py'), '--', str(project / 'vision/worker.py'))
        _require(tuple(command.argv[:6]) == prefix and Path(command.cwd).resolve() == project.resolve(),
                 'trusted_worker_prefix_mismatch', 503)
        self._owned(command.launch_receipt)
        _require(command.env.get('PROTOTYPE_ENV') == 'vision' and
            command.env.get('PROTOTYPE_WORKER_LAUNCH_RECEIPT') == str(command.launch_receipt),
            'trusted_worker_environment_mismatch', 503)
        values, flags = {}, set()
        parts = command.argv[6:]
        index = 0
        allowed = {'--input-file', '--device', '--engine', '--weights', '--session-id', '--offline-origin',
            '--offline-origin-kind', '--tracker', '--input-size', '--cpu-threads', '--cpu-core-type',
            '--opencv-threads', '--inference-requests', '--max-fps', '--max-frames', '--pipelined-output'}
        while index < len(parts):
            key = parts[index]
            _require(key in allowed and key not in flags, 'noncanonical_worker_flag', 503)
            flags.add(key)
            if key == '--pipelined-output':
                index += 1
                continue
            _require(index + 1 < len(parts), 'missing_worker_flag_value', 503)
            values[key] = parts[index + 1]
            index += 2
        expected = {'--input-file': str(spec.input.path), '--device': 'cpu', '--engine': 'openvino',
            '--weights': str(spec.input.model_path), '--session-id': spec.session_id,
            '--offline-origin-kind': spec.input.origin_kind, '--tracker': 'motion', '--input-size': '640',
            '--cpu-threads': '6', '--cpu-core-type': 'performance', '--opencv-threads': '1', '--inference-requests': '1'}
        _require(all(values.get(key) == value for key, value in expected.items()) and
            '--pipelined-output' in flags and _stamp(values.get('--offline-origin')) == _stamp(spec.input.origin),
            'worker_configuration_mismatch', 503)
        _require(values.get('--max-frames') == (str(spec.input.frame_limit) if spec.input.frame_limit is not None else None),
                 'worker_frame_limit_mismatch', 503)
        if '--max-fps' in values:
            _require(values['--max-fps'] == '30', 'worker_cap_mismatch', 503)

    def _counts(self, run_id):
        value = self.get_run(run_id)
        with self._sessions() as db:
            result = {}
            for name, model in (('persisted_tracks', VehicleTrack), ('persisted_passages', PassageEvent), ('persisted_turns', TurningEvent)):
                result[name] = db.scalar(select(func.count()).select_from(model).where(
                    model.camera_id == _uuid(value['camera_id']), model.session_id == _uuid(value['session_id'])))
            session = db.get(AnalysisSession, _uuid(value['session_id']))
            watermark = session.last_frame_id if session is not None else None
            closed = session is not None and session.ended_at is not None
        return result, watermark, closed

    def _execute(self, run_id, item, live):
        directory = self._directory(run_id)
        value = self.get_run(run_id)
        sid = value['session_id']
        writer, child, stderr_thread, timer = None, None, None, None
        error, ready, previous, last_accepted, return_code = None, False, -1, -1, None
        clock_state = None
        progress = {'processed_frames': 0, 'accepted_frames': 0, 'rejected_frames': 0}
        try:
            retained = self._retain(item, run_id, directory)
            _require(type(retained) is dict and set(retained) == {'mode', 'sha256', 'bytes', 'duration_seconds',
                'duration_basis', 'manifest_sha256'} and retained['mode'] == 'retained_input_copy'
                and retained['sha256'] == item.input_sha256 and type(retained['bytes']) is int
                and retained['bytes'] == item.path.stat().st_size and retained['bytes'] > 0
                and retained['duration_basis'] in ('measured_metadata', 'declared', 'unknown')
                and isinstance(retained['manifest_sha256'], str) and _SHA.fullmatch(retained['manifest_sha256']),
                'invalid_retention_receipt', 503)
            duration = retained['duration_seconds']
            _require(duration is None or type(duration) in (int, float) and math.isfinite(duration) and duration > 0,
                     'invalid_retention_duration', 503)
            _require(retained['duration_basis'] != 'unknown' or duration is None, 'unknown_retention_duration_required', 503)
            self._update(run_id, retention=retained)
            if live.stop.is_set():
                self._update(run_id, state='stopped', drain_state='drained', journal_pending=0)
                return
            command = self._factory(WorkerSpec(run_id, sid, item, self._config))
            self._validate_command(command, WorkerSpec(run_id, sid, item, self._config))
            writer = TrackWriter('trusted-injected-session-factory', directory / 'journal.sqlite', session_factory=self._sessions)
            writer.prepare_capture(_uuid(self._config.camera_id), _uuid(str(item.model_id)),
                counting_context=self._config.counting_context, turning_context=self._config.turning_context)
            writer.open()
            child = self._executor.spawn(command)
            with self._lock:
                live.child = child
            _require(child.stdout is not None and child.stderr is not None, 'captured_worker_streams_required', 503)
            def copy_stderr():
                with (directory / 'worker.stderr.log').open('w', encoding='utf-8') as handle:
                    remaining = 16 * 1024 * 1024
                    for block in iter(lambda: child.stderr.read(4096), ''):
                        if remaining > 0:
                            handle.write(block[:remaining])
                            remaining -= len(block)
            stderr_thread = threading.Thread(target=copy_stderr, daemon=True)
            stderr_thread.start()
            expired = threading.Event()
            def watchdog():
                if child.poll() is None:
                    expired.set()
                    self._executor.kill(child)
            timer = threading.Timer(900, watchdog)
            timer.start()
            self._update(run_id, state='running')
            if live.stop.is_set():
                self._executor.request_stop(child)
            with (directory / 'worker.ndjson').open('w', encoding='utf-8') as raw:
                while True:
                    line = child.stdout.readline(2 * 1024 * 1024 + 1)
                    if not line:
                        break
                    _require(len(line) <= 2 * 1024 * 1024 and line.endswith('\n'), 'invalid_worker_message', 503)
                    raw.write(line)
                    message = json.loads(line)
                    if message.get('type') == 'ready':
                        _require(not ready and self._validator._validate_runtime(message, sid) is not None,
                                 'worker_runtime_rejected', 503)
                        ready = True
                        _atomic(directory / 'worker-ready.json', message)
                    elif message.get('type') == 'frame':
                        progress['processed_frames'] += 1
                        frame = self._validator._validate_frame(message, sid)
                        if frame is None or not ready or frame['frame_id'] <= previous:
                            progress['rejected_frames'] += 1
                            raise PrototypeRunError(503, 'worker_frame_rejected')
                        previous = frame['frame_id']
                        clock = frame.get('source_time') or {}
                        anchor = clock.get('observation_anchor')
                        try:
                            _require(not (frame.get('speed') or {}).get('measurements'), 'prototype_speed_disabled', 503)
                            _require(isinstance(anchor, dict) and anchor.get('epoch') == clock.get('epoch') and
                                _stamp(anchor.get('anchor_utc')) == _stamp(item.origin) and
                                anchor.get('origin_kind') == item.origin_kind,
                                'prototype_file_clock_mapping_missing', 503)
                            clock_state = _frame_clock(frame, item, clock_state)
                        except PrototypeRunError:
                            progress['rejected_frames'] += 1
                            raise
                        accepted = writer.submit_frame(_uuid(self._config.camera_id), sid, previous,
                            frame['timestamp'], frame['objects'], tracking=frame.get('tracking'),
                            source_time=frame.get('source_time'), **({'speed': frame['speed']} if 'speed' in frame else {}))
                        progress['accepted_frames' if accepted else 'rejected_frames'] += 1
                        if accepted:
                            last_accepted = previous
                            self._publish_processing_frame(run_id, item, frame)
                            self._retain_review_frame(run_id, item, frame, message)
                        updates = {**progress, 'observed_end': _stamp(frame['timestamp']),
                            'journal_pending': writer.snapshot()['journal_pending']}
                        current = self.get_run(run_id)
                        if current['observed_start'] is None:
                            updates.update(observed_start=_stamp(frame['timestamp']), source_epoch=clock.get('epoch'),
                                first_pts=(clock.get('observation_anchor') or {}).get('anchor_pts', clock.get('pts')),
                                time_base_num=clock.get('time_base_num'), time_base_den=clock.get('time_base_den'))
                        self._update(run_id, **updates)
                        _require(accepted, 'prototype_ingress_rejected', 503)
                    elif message.get('type') == 'error':
                        raise PrototypeRunError(503, 'prototype_worker_failed')
            return_code = self._executor.wait(child, 20)
            _require(return_code is not None and not expired.is_set(), 'prototype_worker_timeout', 503)
            _require(live.stop.is_set() or return_code == 0 and ready and progress['processed_frames'] > 0,
                     'prototype_worker_failed', 503)
        except Exception as exc:
            error = exc.code if isinstance(exc, PrototypeRunError) else 'prototype_run_failed'
        finally:
            if timer is not None:
                timer.cancel()
            if child is not None and child.poll() is None:
                try:
                    self._executor.kill(child)
                    self._executor.wait(child, 10)
                except Exception:
                    error = error or 'owned_worker_stop_failed'
            if stderr_thread is not None:
                stderr_thread.join(timeout=5)
            if child is not None:
                for pipe in (child.stdout, child.stderr):
                    if pipe is not None:
                        pipe.close()
            if writer is not None:
                try:
                    self._update(run_id, state='draining', **progress)
                    _require(writer.end_session(sid, 'prototype_stopped' if live.stop.is_set() else 'prototype_file_complete'),
                             'prototype_close_not_owned', 503)
                    closed = writer.close(timeout=30)
                    _atomic(directory / 'close-receipt.json', closed)
                    _require(closed['completed'], 'prototype_journal_close_incomplete', 503)
                    drain = {'state': 'pending', 'last_observed_backlog': None, 'steps': [],
                        'deadline_scope': 'between_synchronous_calls_not_hard_OS_wall'}
                    try:
                        deadline = time.monotonic() + 30
                        with sqlite3.connect(directory / 'journal.sqlite', timeout=2) as db:
                            remaining = db.execute('select count(*) from track_outbox').fetchone()[0]
                            drain['last_observed_backlog'] = remaining
                            while remaining:
                                _require(time.monotonic() < deadline, 'prototype_drain_timeout', 503)
                                before = remaining
                                writer._replay(db)
                                remaining = db.execute('select count(*) from track_outbox').fetchone()[0]
                                drain['last_observed_backlog'] = remaining
                                drain['steps'].append({'before': before, 'after': remaining})
                                _require(remaining < before and time.monotonic() < deadline, 'prototype_drain_stalled', 503)
                        drain['state'] = 'drained'
                    finally:
                        _atomic(directory / 'drain-receipt.json', drain)
                    counts, watermark, session_closed = self._counts(run_id)
                    _require(progress['accepted_frames'] == 0 or session_closed and watermark == last_accepted,
                             'prototype_PG_watermark_incomplete', 503)
                    _require(_file_hash(item.path) == item.input_sha256 and _file_hash(item.model_path) == item.model_sha256,
                             'registered_input_changed', 503)
                    self._update(run_id, **counts, journal_pending=0, drain_state='drained', **progress)
                except Exception as exc:
                    error = error or (exc.code if isinstance(exc, PrototypeRunError) else 'prototype_drain_failed')
                    self._update(run_id, journal_pending=writer.snapshot()['journal_pending'], drain_state='failed', **progress)
            elif not progress['accepted_frames']:
                # Nothing reached ingress; an input/retention/command failure
                # must not fabricate a backlog or permanently fence a new run.
                self._update(run_id, journal_pending=0, drain_state='drained', **progress)
            value = self.get_run(run_id)
            if value['drain_state'] == 'drained':
                # Final index bytes and digest are stable before the terminal
                # status is hashed by resolve_run. GET never changes the index.
                try:
                    with self._lock:
                        self._publish_evidence(run_id, self._evidence_index(run_id))
                except Exception as exc:
                    error = error or (exc.code if isinstance(exc, PrototypeRunError) else 'review_evidence_storage_unavailable')
            if self._analysis_slot is not None and value['drain_state'] == 'drained' and (
                    child is None or child.poll() is not None):
                self._analysis_slot.release('file', run_id, drained=True, child_exited=True)
                self._update(run_id, analysis_slot_state='released')
            if value['state'] not in TERMINAL:
                self._update(run_id, state='failed' if error else 'stopped' if live.stop.is_set() else 'completed', error_code=error)

    def close(self, timeout=30):
        with self._lock:
            self._closing = True
            active = [(run_id, live) for run_id, live in self._live.items() if live.thread and live.thread.is_alive()]
        for run_id, _ in active:
            self.stop(run_id)
        deadline = time.monotonic() + max(0, timeout)
        for _, live in active:
            live.thread.join(timeout=max(0, deadline - time.monotonic()))
        return {'completed': all(not live.thread.is_alive() for _, live in active),
                'runs': [self.get_run(run_id) for run_id, _ in active]}
