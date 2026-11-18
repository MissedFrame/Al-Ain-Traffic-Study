"""Pure, bounded browser-frame wire contract. No model, API or storage imports."""
from __future__ import annotations

import base64
import binascii
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import math
import re
import threading
from uuid import UUID

MAX_LINE_BYTES = 2 * 1024 * 1024
MAX_JPEG_BYTES = 1024 * 1024
MAX_OBJECTS = 300
MAX_METADATA_BYTES = 64 * 1024
MAX_SAFE_INT = 2**53 - 1
_SHA = re.compile(r'[0-9a-f]{64}\Z')
_IDENTITY = {'run_id', 'segment_run_id', 'camera_id', 'session_id', 'source_epoch',
             'segment_revision', 'capture_origin', 'geometry_sha256'}
_REQUEST = {'schema_version', 'run_id', 'segment_run_id', 'session_id', 'source_epoch',
            'segment_revision', 'sequence', 'browser_media_time', 'source_width',
            'source_height', 'width', 'height', 'input_sha256', 'image_jpeg_base64'}


class LiveProtocolError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class AnalysisBusy(LiveProtocolError):
    """Shared CPU ownership is held, fenced or not positively released."""
    status_code = 409

    def __init__(self):
        super().__init__('analysis_busy')


class AnalysisSlot:
    """One file/live inference owner; no process, filesystem or database work.

    The trusted assembly restores every unresolved persisted owner before
    exposing either controller. Restoration fences even same-owner admission;
    only the recovery owner may supply positive child-exit AND drain evidence.
    Multiple restored records stay blocked until each is positively recovered.
    None of these short atomic methods may enclose the caller's blocking work.
    """
    def __init__(self):
        self._lock = threading.Lock()
        self._owners = {}  # (kind, canonical owner UUID) -> restored/fenced bool

    @staticmethod
    def _key(kind, owner_id):
        _check(type(kind) is str and kind in ('file', 'live'))
        _uuid(owner_id)
        return kind, owner_id

    def acquire(self, kind, owner_id) -> None:
        key = self._key(kind, owner_id)
        with self._lock:
            if not self._owners:
                self._owners[key] = False
            elif len(self._owners) != 1 or key not in self._owners or self._owners[key]:
                raise AnalysisBusy()
            # Reattaching the existing unfenced owner does not allocate another slot.

    def restore(self, kind, owner_id) -> None:
        """Fence a persisted unresolved owner; this never revives a lease/child."""
        key = self._key(kind, owner_id)
        with self._lock:
            self._owners[key] = True

    def release(self, kind, owner_id, *, drained: bool, child_exited: bool) -> None:
        key = self._key(kind, owner_id)
        with self._lock:
            if drained is not True or child_exited is not True:
                raise AnalysisBusy()
            if not self._owners:
                return  # Repeated positive close after the owner already released.
            if key not in self._owners:
                raise AnalysisBusy()
            del self._owners[key]

    def snapshot(self) -> tuple[tuple[str, str, bool], ...]:
        """Immutable diagnostics only; not process/drain recovery authority."""
        with self._lock:
            return tuple((kind, owner, self._owners[(kind, owner)])
                         for kind, owner in sorted(self._owners))


def _check(condition, code='live_protocol_invalid'):
    if not condition:
        raise LiveProtocolError(code)


def _integer(value, minimum=0, maximum=MAX_SAFE_INT):
    return type(value) is int and minimum <= value <= maximum


def _finite(value, minimum=0, maximum=None):
    try:
        return (type(value) in (int, float) and math.isfinite(value) and value >= minimum and
                (maximum is None or value <= maximum))
    except (ValueError, OverflowError):
        return False


def _hash(value):
    return type(value) is str and _SHA.fullmatch(value) is not None


def _uuid(value):
    try:
        _check(type(value) is str and str(UUID(value)) == value)
    except (ValueError, TypeError, AttributeError):
        raise LiveProtocolError('live_protocol_invalid') from None
    return value


def canonical_json(value) -> bytes:
    try:
        return json.dumps(value, sort_keys=True, separators=(',', ':'),
                          ensure_ascii=False, allow_nan=False).encode('utf-8')
    except (ValueError, TypeError, UnicodeError, RecursionError, OverflowError):
        raise LiveProtocolError('live_protocol_invalid') from None


def sha256_json(value) -> str:
    return hashlib.sha256(canonical_json(value)).hexdigest()


def encode_line(message) -> bytes:
    _check(type(message) is dict)
    result = canonical_json(message) + b'\n'
    _check(len(result) <= MAX_LINE_BYTES)
    return result


def read_bounded_line(stream) -> dict | None:
    """One complete UTF-8 JSON object; never read an unbounded line."""
    raw = stream.readline(MAX_LINE_BYTES + 1)
    if raw in (b'', ''):
        return None
    try:
        if type(raw) is str:
            raw = raw.encode('utf-8')
        _check(type(raw) is bytes and len(raw) <= MAX_LINE_BYTES and raw.endswith(b'\n'))

        def pairs(items):
            result = {}
            for key, value in items:
                _check(key not in result)
                result[key] = value
            return result

        def invalid(_):
            raise LiveProtocolError('live_protocol_invalid')

        result = json.loads(raw.decode('utf-8'), object_pairs_hook=pairs, parse_constant=invalid)
        _check(type(result) is dict)
        canonical_json(result)  # Also reject exponent overflow/nonfinite nested values.
        return result
    except (ValueError, TypeError, UnicodeError, RecursionError, OverflowError):
        raise LiveProtocolError('live_protocol_invalid') from None


def validate_identity(value) -> dict:
    _check(type(value) is dict and set(value) == _IDENTITY)
    for key in ('run_id', 'segment_run_id', 'camera_id', 'session_id', 'source_epoch'):
        _uuid(value[key])
    _check(_integer(value['segment_revision']) and value['capture_origin'] in
           ('browser_video', 'automated_fixture'))
    _check((value['segment_revision'] == 0 and value['geometry_sha256'] is None) or
           (value['segment_revision'] >= 1 and _hash(value['geometry_sha256'])))
    _check(value['run_id'] != value['segment_run_id'])
    return deepcopy(value)


def validate_reset(previous: dict, new: dict) -> dict:
    old, current = validate_identity(previous), validate_identity(new)
    _check(all(current[key] == old[key] for key in ('run_id', 'source_epoch', 'capture_origin')) and
           current['segment_revision'] > old['segment_revision'] and
           all(current[key] != old[key] for key in ('segment_run_id', 'camera_id', 'session_id')),
           'live_identity_conflict')
    return current


def parse_utc(value) -> datetime:
    try:
        _check(type(value) is str and len(value) <= 80)
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
        _check(result.tzinfo is not None and result.utcoffset() is not None)
        return result.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        raise LiveProtocolError('live_protocol_invalid') from None


def format_utc(value: datetime) -> str:
    try:
        _check(isinstance(value, datetime) and value.tzinfo is not None and
               value.utcoffset() is not None)
        return value.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')
    except (ValueError, TypeError, OverflowError):
        raise LiveProtocolError('live_protocol_invalid') from None


def decode_jpeg(encoded, *, width=None, height=None, max_width=1280,
                max_height=1280, max_pixels=1638400) -> tuple[bytes, int, int]:
    """Bound and inspect JPEG before native decode. Reject EXIF/rotation metadata."""
    code = 'live_image_invalid'
    try:
        _check(type(encoded) is str and len(encoded) <= ((MAX_JPEG_BYTES + 2) // 3) * 4, code)
        data = base64.b64decode(encoded, validate=True)
        _check(base64.b64encode(data).decode('ascii') == encoded and
               4 <= len(data) <= MAX_JPEG_BYTES and data[:2] == b'\xff\xd8' and
               data[-2:] == b'\xff\xd9', code)
        offset, dimensions, scan = 2, None, False
        while offset < len(data) - 2:
            _check(data[offset] == 255, code)
            while offset < len(data) and data[offset] == 255:
                offset += 1
            _check(offset < len(data), code)
            marker = data[offset]
            offset += 1
            _check(marker not in (0, 0xd8, 0xd9), code)
            if marker == 0x01 or 0xd0 <= marker <= 0xd7:
                continue
            _check(offset + 2 <= len(data), code)
            size = int.from_bytes(data[offset:offset + 2], 'big')
            _check(size >= 2 and offset + size <= len(data) - 2, code)
            payload = data[offset + 2:offset + size]
            # EXIF orientation and Adobe transforms are not part of this browser plane contract.
            _check(not (marker == 0xe1 or (marker == 0xee and payload.startswith(b'Adobe'))), code)
            if marker in (0xc0, 0xc1, 0xc2):
                _check(dimensions is None and len(payload) >= 6 and payload[0] == 8, code)
                h, w, components = int.from_bytes(payload[1:3], 'big'), int.from_bytes(payload[3:5], 'big'), payload[5]
                _check(components in (1, 3) and len(payload) == 6 + 3 * components and
                       1 <= w <= max_width and 1 <= h <= max_height and w * h <= max_pixels, code)
                dimensions = (w, h)
            elif 0xc0 <= marker <= 0xcf and marker not in (0xc4, 0xc8, 0xcc):
                raise LiveProtocolError(code)
            if marker == 0xda:
                _check(dimensions is not None and len(payload) >= 4, code)
                scan = True
                break
            offset += size
        _check(scan and dimensions is not None, code)
        w, h = dimensions
        _check((width is None or type(width) is int and width == w) and
               (height is None or type(height) is int and height == h), code)
        return data, w, h
    except (ValueError, TypeError, UnicodeError, IndexError, OverflowError, binascii.Error):
        raise LiveProtocolError(code) from None


def validate_request(value) -> dict:
    _check(type(value) is dict and set(value) == _REQUEST)
    _check(type(value['schema_version']) is int and value['schema_version'] == 1)
    for key in ('run_id', 'segment_run_id', 'session_id', 'source_epoch'):
        _uuid(value[key])
    _check(_integer(value['segment_revision']) and _integer(value['sequence'], 1))
    media = value['browser_media_time']
    _check(_finite(media))
    sw, sh, w, h = (value[key] for key in ('source_width', 'source_height', 'width', 'height'))
    _check(_integer(sw, 1, 4096) and _integer(sh, 1, 4096) and sw * sh <= 8388608)
    _check(_integer(w, 1, 1280) and _integer(h, 1, 1280) and w * h <= 1638400)
    _check(sw * h == sh * w, 'live_image_invalid')
    data, _, _ = decode_jpeg(value['image_jpeg_base64'], width=w, height=h)
    _check(_hash(value['input_sha256']) and hashlib.sha256(data).hexdigest() == value['input_sha256'],
           'live_input_hash_conflict')
    result = deepcopy(value)
    result['browser_media_time'] = float(media)
    _check(len(canonical_json(result)) + 1 <= MAX_LINE_BYTES)
    return result


def validate_ready(value, *, model_sha256, protocol_sha256) -> dict:
    code = 'live_worker_protocol'
    _check(type(value) is dict and set(value) == {'v', 'type', 'model_sha256', 'protocol_sha256', 'runtime'} and
           type(value['v']) is int and value['v'] == 1 and value['type'] == 'ready' and
           _hash(model_sha256) and value['model_sha256'] == model_sha256 and
           _hash(protocol_sha256) and value['protocol_sha256'] == protocol_sha256 and
           type(value['runtime']) is dict and len(canonical_json(value['runtime'])) <= MAX_METADATA_BYTES, code)
    runtime = value['runtime']
    _check(runtime.get('runtime_backend') == 'openvino' and runtime.get('device') == 'cpu' and
           runtime.get('requested_device') == 'cpu' and runtime.get('execution_provider') == 'OpenVINOCPU' and
           runtime.get('fallback_reason') is None and type(runtime.get('runtime_properties')) is dict and
           type(runtime['runtime_properties'].get('requested_threads')) is int and
           runtime['runtime_properties']['requested_threads'] == 6, code)
    return deepcopy(value)


def validate_frame_response(value, *, identity, request, request_sha256, frame_id, timestamp) -> dict:
    code = 'live_worker_protocol'
    _check(type(value) is dict and set(value) == {'v', 'type', 'identity', 'sequence', 'request_sha256',
           'input_sha256', 'frame_id', 'timestamp', 'clock_basis', 'browser_media_time', 'frame'}, code)
    _check(type(value['v']) is int and value['v'] == 1 and value['type'] == 'frame' and
           validate_identity(value['identity']) == identity and type(value['sequence']) is int and
           value['sequence'] == request['sequence'] and value['request_sha256'] == request_sha256 and
           value['input_sha256'] == request['input_sha256'] and type(value['frame_id']) is int and
           value['frame_id'] == frame_id and value['timestamp'] == timestamp and
           value['clock_basis'] == 'server_receive_utc' and
           type(value['browser_media_time']) in (int, float) and
           value['browser_media_time'] == request['browser_media_time'], code)
    parse_utc(timestamp)
    frame = value['frame']
    _check(type(frame) is dict and frame.get('type') == 'frame' and frame.get('session_id') == identity['session_id'] and
           type(frame.get('frame_id')) is int and frame['frame_id'] == frame_id and frame.get('timestamp') == timestamp and
           type(frame.get('width')) is int and frame['width'] == request['width'] and
           type(frame.get('height')) is int and frame['height'] == request['height'] and
           frame.get('source_time') is None and 'observation_anchor' not in frame, code)
    speed = frame.get('speed')
    _check(speed is None or type(speed) is dict and not speed.get('measurements'), code)
    for key in ('inference_ms', 'inference_fps'):
        number = frame.get(key)
        _check(_finite(number), code)
    objects, tracking = frame.get('objects'), frame.get('tracking')
    _check(type(objects) is list and len(objects) <= MAX_OBJECTS and type(tracking) is dict and
           tracking.get('algorithm') in ('motion_v1', 'motion_v2') and
           _integer(tracking.get('min_hits'), 2, 10) and
           _finite(tracking.get('max_lost_seconds'), minimum=.1, maximum=5), code)
    ended = tracking.get('ended_ids')
    _check(type(ended) is list and len(ended) <= 512 and len(canonical_json(tracking)) <= MAX_METADATA_BYTES, code)

    def track_identity(track):
        if type(track) is not str or len(track) > 128:
            return False
        prefix, separator, suffix = track.rpartition(':')
        return bool(separator and prefix == identity['session_id'] and len(suffix) <= 19 and
                    suffix.isascii() and suffix.isdecimal() and 0 < int(suffix) < 2**63)

    _check(all(track_identity(track) for track in ended) and len(set(ended)) == len(ended), code)
    seen = set()
    for obj in objects:
        _check(type(obj) is dict, code)
        track = obj.get('track_id')
        prefix, separator, suffix = track.rpartition(':') if type(track) is str else ('', '', '')
        _check(track_identity(track) and track not in seen and
               track not in ended and type(obj.get('label')) is str and 1 <= len(obj['label']) <= 120 and
               type(obj.get('confirmed')) is bool, code)
        seen.add(track)
        confidence, box = obj.get('confidence'), obj.get('box')
        _check(_finite(confidence, maximum=1) and type(box) is list and len(box) == 4 and
               all(_finite(n, maximum=1) for n in box) and box[0] <= box[2] and box[1] <= box[3], code)
        hits, first = obj.get('track_hits'), obj.get('first_frame_id')
        _check(_integer(first, 0, frame_id) and _integer(hits, 1, frame_id - first + 1) and
               obj['confirmed'] == (hits >= tracking['min_hits']) and
               parse_utc(obj.get('first_seen_at')) <= parse_utc(timestamp), code)
        if 'observed' in obj:
            _check(type(obj['observed']) is bool, code)
    metadata = {key: item for key, item in frame.items() if key not in ('objects', 'image_jpeg_base64')}
    _check(len(canonical_json(metadata)) <= MAX_METADATA_BYTES, code)
    image, w, h = decode_jpeg(frame.get('image_jpeg_base64'))
    _check(len(encode_line(value)) <= MAX_LINE_BYTES, code)
    return {'schema_version': 1, 'identity': deepcopy(identity), 'sequence': request['sequence'],
            'request_sha256': request_sha256, 'input_sha256': request['input_sha256'],
            'frame_id': frame_id, 'server_received_utc': timestamp, 'clock_basis': 'server_receive_utc',
            'browser_media_time': request['browser_media_time'], 'reattached': False,
            'image_width': w, 'image_height': h, 'image_sha256': hashlib.sha256(image).hexdigest(),
            'frame': deepcopy(frame)}
