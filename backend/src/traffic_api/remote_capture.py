"""Invite-scoped browser recording and CPU analysis for the operator dashboard."""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import threading
import time
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.routing import APIRoute
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from traffic_api.live_frame_protocol import LiveProtocolError, sha256_json, validate_request
from traffic_api.models import Camera
from traffic_api.tracking import CaptureRegistrationError


_LEASE_SECONDS = 30
_INVITE_SECONDS = 60 * 60
_MAX_RUN_SECONDS = 30 * 60
_MAX_INVITES = 64
_MAX_RUNS = 128
_MAX_CHUNKS = 4096
_MAX_JPEG_BYTES = 1024 * 1024
_MAX_CHUNK_BYTES = 2 * 1024 * 1024
_MAX_RECORDING_BYTES = 512 * 1024 * 1024
_MAX_ARCHIVE_BYTES = 4 * 1024 * 1024 * 1024
_TOKEN = re.compile(r'[A-Za-z0-9_-]{43}\Z')
_TERMINAL = {'stopped', 'failed'}
_MESSAGES = {
    'invalid_request': 'The request did not match the expected format.',
    'request_too_large': 'The submitted media exceeded its size limit.',
    'request_timeout': 'The request body did not arrive in time.',
    'content_type_required': 'This operation requires application/json.',
    'invalid_invite': 'This invitation is invalid, expired or already used.',
    'unauthorized': 'The guest session is invalid or expired.',
    'not_found': 'The requested resource is unavailable.',
    'local_access_required': 'This action is available only on the local dashboard.',
    'viewpoint_unavailable': 'The registered viewpoint is unavailable.',
    'capture_busy': 'The capture slot is in use or is still closing.',
    'run_not_recording': 'The run is not accepting media.',
    'sequence_conflict': 'Media sequence or retry data does not match.',
    'operation_in_progress': 'A media request is already in progress.',
    'capture_limit': 'A guest capture limit was reached.',
    'capture_unavailable': 'Guest capture is temporarily unavailable.',
    'worker_unavailable': 'The CPU analysis worker could not complete the request.',
    'analysis_unavailable': 'Live CPU analysis stopped. Video recording can continue.',
    'recording_unavailable': 'The recording could not be saved.',
    'persistence_unavailable': 'Tracking metadata could not be saved.',
}
_LOG = logging.getLogger(__name__)


class RemoteError(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status, self.code = status, code


def _check(condition, status=422, code='invalid_request'):
    if not condition:
        raise RemoteError(status, code)


def _uuid(value):
    try:
        identifier = UUID(value) if isinstance(value, str) else None
    except ValueError:
        identifier = None
    _check(identifier is not None and str(identifier) == value)
    return identifier


def _digest(value):
    return hashlib.sha256(value).hexdigest()


def _token_key(value, code='unauthorized'):
    _check(isinstance(value, str) and _TOKEN.fullmatch(value), 401, code)
    return _digest(value.encode('ascii'))


def _integer(value, minimum, maximum):
    _check(type(value) is int and minimum <= value <= maximum)
    return value


def _media(value, maximum):
    _check(type(value) is str)
    _check(len(value) <= 4 * ((maximum + 2) // 3), 413, 'request_too_large')
    try:
        decoded = base64.b64decode(value, validate=True)
    except ValueError:
        raise RemoteError(422, 'invalid_request') from None
    _check(len(decoded) <= maximum, 413, 'request_too_large')
    _check(bool(decoded) and base64.b64encode(decoded).decode('ascii') == value)
    return decoded


def _schema(data, *keys):
    _check(type(data) is dict and data.keys() == set(keys))


def _regular_file(path):
    try:
        attributes = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISREG(attributes.st_mode) and not (
        getattr(attributes, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _ebml_integer(data, offset, *, identifier=False):
    if offset >= len(data) or data[offset] == 0:
        raise ValueError('Invalid EBML integer')
    width = 9 - data[offset].bit_length()
    end = offset + width
    if end > len(data) or (identifier and width > 4):
        raise ValueError('Invalid EBML length')
    value = int.from_bytes(data[offset:end], 'big')
    if not identifier:
        mask = (1 << (7 * width)) - 1
        value &= mask
        if value == mask:
            raise ValueError('Unknown EBML header size')
    return value, end


def _is_webm(path):
    # ffprobe uses a common demuxer for Matroska and WebM. The EBML DocType
    # distinguishes the formats before the native decoder sees the file.
    with path.open('rb') as stream:
        header = stream.read(4096)
    if not header.startswith(b'\x1a\x45\xdf\xa3'):
        return False
    size, start = _ebml_integer(header, 4)
    end = start + size
    if end > len(header):
        return False
    offset = start
    doctype = None
    while offset < end:
        element_id, offset = _ebml_integer(header, offset, identifier=True)
        size, offset = _ebml_integer(header, offset)
        if offset + size > end:
            return False
        if element_id == 0x4282:
            if doctype is not None:
                return False
            doctype = header[offset:offset + size]
        offset += size
    return doctype == b'webm'


def verify_recording(path):
    """Check local VP8 video and decoded frames. Streaming WebM can omit duration."""
    probe = shutil.which('ffprobe')
    decoder = shutil.which('ffmpeg')
    if not probe or not decoder:
        return False
    common = ['-v', 'error', '-max_alloc', '67108864', '-protocol_whitelist', 'file', '-f', 'matroska']
    try:
        if not _is_webm(path):
            return False
        result = subprocess.run(
            [probe, *common, '-show_entries', 'stream=codec_name,codec_type,width,height',
             '-of', 'json', str(path)], capture_output=True, timeout=10, check=True)
        streams = json.loads(result.stdout)['streams']
        if len(streams) != 1:
            return False
        stream = streams[0]
        width, height = stream.get('width', 0), stream.get('height', 0)
        if (stream.get('codec_name') != 'vp8' or stream.get('codec_type') != 'video'
                or not (1 <= width <= 4096 and 1 <= height <= 4096 and width * height <= 8388608)):
            return False
        # One output byte per decoded frame caps the result without obscuring
        # late corruption. Reaching the cap is not an EOF receipt.
        output_limit = 120 * _MAX_RUN_SECONDS + 1
        decoded = subprocess.run(
            [decoder, '-nostdin', '-xerror', '-threads', '1', *common, '-i', str(path),
             '-map', '0:v:0', '-fps_mode', 'passthrough', '-vf', 'scale=1:1',
             '-pix_fmt', 'gray', '-fs', str(output_limit), '-f', 'rawvideo', '-'],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=180, check=True)
        return 0 < len(decoded.stdout) < output_limit and not decoded.stderr
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return False


@dataclass
class Invite:
    id: str
    camera_id: UUID | None
    expires: float
    expires_at: str
    invite_key: str | None
    access_key: str | None = None
    access_until: float = 0
    revoked: bool = False

    def view(self, now):
        if self.revoked:
            state = 'revoked'
        elif self.access_key and now < self.access_until:
            state = 'redeemed'
        elif self.invite_key and now < self.expires:
            state = 'available'
        else:
            state = 'expired'
        return {'invite_id': self.id, 'camera_id': str(self.camera_id) if self.camera_id is not None else None,
                'expires_at': self.expires_at, 'state': state}


@dataclass
class Run:
    id: str
    session_id: str
    invite: Invite
    request_id: str
    source_epoch: str
    segment_id: str
    lease_until: float
    deadline: float
    media_until: float | None = None
    state: str = 'starting'
    reason: str | None = None
    failed: bool = False
    closing_request: tuple[int, bool] | None = None
    frames_analysed: int = 0
    bytes_saved: int = 0
    archive_at_start: int = 0
    chunk_digests: list[str] = field(default_factory=list)
    recording_status: str = 'pending'
    analysis_status: str = 'starting'
    analysis_reason: str | None = None
    study_status: str = 'not_assigned'
    study_reason: str | None = None
    worker: object | None = None
    prepared: bool = False
    close_enqueued: bool = False
    last_frame: tuple[str, dict] | None = None
    frame_lock: threading.Lock = field(default_factory=threading.Lock)
    chunk_lock: threading.Lock = field(default_factory=threading.Lock)

    def identity(self):
        return {'run_id': self.id, 'session_id': self.session_id,
                'camera_id': str(self.invite.camera_id or self.id), 'source_epoch': self.source_epoch,
                'segment_run_id': self.segment_id, 'segment_revision': 0,
                'capture_origin': 'browser_video', 'geometry_sha256': None}

    def view(self):
        return {'id': self.id, 'session_id': self.session_id, 'state': self.state,
                'reason': self.reason, 'frames_analysed': self.frames_analysed,
                'chunks_saved': len(self.chunk_digests), 'bytes_saved': self.bytes_saved,
                'recording_status': self.recording_status,
                'download_available': self.recording_status in ('complete', 'partial'),
                'analysis_status': self.analysis_status, 'analysis_reason': self.analysis_reason,
                'study_status': self.study_status, 'study_reason': self.study_reason}


class RemoteCapture:
    def __init__(self, *, action_lock, host_stopped, sessions, persistence, worker_factory,
                 root, clock=time.monotonic, recording_probe=verify_recording):
        self._guard = action_lock
        self._host_stopped = host_stopped
        self._sessions = sessions
        self._persistence = persistence
        self._worker_factory = worker_factory
        self._root = Path(root).resolve()
        self._clock = clock
        self._probe = recording_probe
        self._invites: dict[str, Invite] = {}
        self._runs: dict[str, Run] = {}
        self._requests: dict[tuple[str, str], Run] = {}
        self._active: Run | None = None
        self._closing = False
        self._wake = threading.Event()
        self._monitor: threading.Thread | None = None

    def open(self):
        self._monitor = threading.Thread(target=self._manage, name='remote-capture', daemon=True)
        self._monitor.start()

    def close(self):
        with self._guard:
            self._closing = True
            run = self._active
            if run:
                self._request_stop(run, 'server_shutdown')
        self._wake.set()
        if self._monitor:
            self._monitor.join(timeout=210)
            if self._monitor.is_alive():
                _LOG.error('Remote capture shutdown did not resolve before the deadline')

    def active(self):
        with self._guard:
            return self._active is not None

    def _camera(self, camera_id):
        try:
            with self._sessions() as db:
                camera = db.scalar(select(Camera).where(Camera.id == camera_id, Camera.is_enabled.is_(True)))
                _check(camera is not None and camera.is_enabled, 409, 'viewpoint_unavailable')
                return camera.name
        except SQLAlchemyError:
            raise RemoteError(503, 'capture_unavailable') from None

    def _prune(self, now):
        for invite_id, invite in list(self._invites.items()):
            if invite.revoked or now >= max(invite.expires, invite.access_until):
                if self._active is None or self._active.invite is not invite:
                    del self._invites[invite_id]
        for run_id, run in list(self._runs.items()):
            if len(self._runs) < _MAX_RUNS:
                break
            if run.state in _TERMINAL and (run.invite.revoked or now >= run.invite.access_until):
                del self._runs[run_id]
                self._requests.pop((run.invite.id, run.request_id), None)

    def create_invite(self, data):
        camera_id = None
        if data != {}:
            _schema(data, 'camera_id', 'confirm_viewpoint')
            camera_id = _uuid(data['camera_id'])
            _check(data['confirm_viewpoint'] is True)
            self._camera(camera_id)
        now = self._clock()
        token = secrets.token_urlsafe(32)
        expires_at = (datetime.now(timezone.utc) + timedelta(seconds=_INVITE_SECONDS)).isoformat()
        invite = Invite(str(uuid4()), camera_id, now + _INVITE_SECONDS, expires_at, _token_key(token))
        with self._guard:
            self._prune(now)
            _check(not self._closing and len(self._invites) < _MAX_INVITES, 409, 'capture_limit')
            self._invites[invite.id] = invite
        return {'invite_id': invite.id, 'token': token, 'expires_at': expires_at}

    def list_invites(self):
        with self._guard:
            now = self._clock()
            if self._active:
                self._expire_run(self._active, now)
            recent = [run.view() for run in reversed(self._runs.values()) if run.state in _TERMINAL][:20]
            return {'invites': [invite.view(now) for invite in reversed(self._invites.values())],
                    'active_run': self._active.view() if self._active else None, 'recent_runs': recent}

    def revoke(self, invite_id):
        _uuid(invite_id)
        with self._guard:
            invite = self._invites.get(invite_id)
            _check(invite is not None, 404, 'not_found')
            invite.revoked = True
            invite.invite_key = invite.access_key = None
            if self._active and self._active.invite is invite:
                self._request_stop(self._active, 'invite_revoked')
        return {'invite_id': invite_id, 'state': 'revoked'}

    def redeem(self, data):
        _schema(data, 'token')
        token_key = _token_key(data['token'], 'invalid_invite')
        with self._guard:
            now = self._clock()
            invite = next((item for item in self._invites.values() if item.invite_key == token_key), None)
            _check(invite is not None and not invite.revoked and now < invite.expires, 401, 'invalid_invite')
        name = self._camera(invite.camera_id) if invite.camera_id is not None else None
        token = secrets.token_urlsafe(32)
        with self._guard:
            now = self._clock()
            _check(not self._closing and invite.invite_key == token_key and not invite.revoked
                   and now < invite.expires, 401, 'invalid_invite')
            invite.invite_key = None
            invite.access_key = _token_key(token)
            invite.access_until = now + _INVITE_SECONDS
        return {'access_token': token, 'camera_name': name}

    def _authorized(self, key):
        now = self._clock()
        invite = next((item for item in self._invites.values() if item.access_key == key), None)
        _check(invite is not None and not invite.revoked and now < invite.access_until, 401, 'unauthorized')
        return invite

    def authenticate(self, authorization):
        parts = authorization.split(' ', 1) if isinstance(authorization, str) else []
        _check(len(parts) == 2 and parts[0].lower() == 'bearer', 401, 'unauthorized')
        key = _token_key(parts[1])
        with self._guard:
            self._authorized(key)
        return key

    def _owned(self, key, run_id):
        invite = self._authorized(key)
        run = self._runs.get(run_id)
        _check(run is not None and run.invite is invite, 404, 'not_found')
        self._expire_run(run, self._clock())
        return run

    def start(self, key, data):
        _schema(data, 'request_id')
        request_id = str(_uuid(data['request_id']))
        with self._guard:
            invite = self._authorized(key)
            previous = self._requests.get((invite.id, request_id))
            now = self._clock()
            if previous:
                self._expire_run(previous, now)
                return {'run': previous.view()}
            _check(not self._closing and self._monitor is not None, 503, 'capture_unavailable')
            _check(self._active is None and self._host_stopped(), 409, 'capture_busy')
            self._prune(now)
            _check(len(self._runs) < _MAX_RUNS, 409, 'capture_limit')
            run = Run(str(uuid4()), str(uuid4()), invite, request_id, str(uuid4()), str(uuid4()),
                      now + _LEASE_SECONDS, now + _MAX_RUN_SECONDS,
                      study_status='pending' if invite.camera_id is not None else 'not_assigned')
            self._active = run
            self._runs[run.id] = run
            self._requests[(invite.id, request_id)] = run
            self._wake.set()
            return {'run': run.view()}

    def status(self, key, run_id):
        with self._guard:
            return {'run': self._owned(key, run_id).view()}

    def lease(self, key, run_id, data):
        _schema(data)
        with self._guard:
            run = self._owned(key, run_id)
            if run.state in ('starting', 'recording'):
                run.lease_until = self._clock() + _LEASE_SECONDS
            return {'run': run.view()}

    def stop(self, key, run_id, data):
        _schema(data, 'final_sequence', 'complete')
        sequence = _integer(data['final_sequence'], 0, _MAX_CHUNKS)
        complete = data['complete']
        _check(type(complete) is bool)
        intent = (sequence, complete)
        with self._guard:
            run = self._owned(key, run_id)
            _check(run.closing_request is None or run.closing_request == intent, 409, 'sequence_conflict')
            if run.state in ('starting', 'recording'):
                run.closing_request = intent
                self._request_stop(run, None if complete else 'recording_incomplete')
            return {'run': run.view()}

    def _request_stop(self, run, reason, *, failed=False):
        if run.state in ('starting', 'recording'):
            run.state = 'stopping'
            run.reason = reason
            run.failed = failed
            if run.prepared and run.study_status == 'active':
                run.study_status = 'closing'
            elif failed and run.study_status == 'pending':
                run.study_status = 'failed'
                run.study_reason = reason
            if failed and run.analysis_status == 'starting':
                run.analysis_status = 'failed'
                run.analysis_reason = reason
            self._wake.set()

    def _fail_analysis(self, run):
        run.analysis_status = 'failed'
        run.analysis_reason = 'analysis_worker_failed'
        if run.prepared:
            run.study_status = 'failed'
            run.study_reason = run.study_reason or 'analysis_worker_failed'

    def _expire_run(self, run, now):
        if run.state not in ('starting', 'recording'):
            return
        if now >= run.deadline:
            self._request_stop(run, 'duration_limit')
        elif now >= run.lease_until or now >= run.invite.access_until:
            self._request_stop(run, 'lease_expired')
        elif run.media_until is not None and now >= run.media_until:
            self._request_stop(run, 'recording_media_missing')

    def _stage(self, run_id):
        return self._root / f'{run_id}.upload.webm'

    def _path(self, run_id, *, partial=False):
        suffix = '.partial.webm' if partial else '.webm'
        return self._root / f'{run_id}{suffix}'

    def _archive_size(self):
        total = 0
        for path in self._root.glob('*.webm'):
            if _regular_file(path):
                total += path.stat().st_size
                if total >= _MAX_ARCHIVE_BYTES:
                    break
        return total

    def recording_path(self, run_id):
        _uuid(run_id)
        for candidate in (self._path(run_id), self._path(run_id, partial=True)):
            if _regular_file(candidate):
                return candidate
        raise RemoteError(404, 'not_found')

    def _append(self, run, data):
        mode = 'r+b' if run.bytes_saved else 'xb'
        with self._stage(run.id).open(mode) as handle:
            handle.seek(0, os.SEEK_END)
            offset = handle.tell()
            if offset != run.bytes_saved:
                raise OSError('prior recording size mismatch')
            try:
                if handle.write(data) != len(data):
                    raise OSError('short recording write')
                handle.flush()
                os.fsync(handle.fileno())
            except OSError:
                try:
                    handle.seek(offset)
                    handle.truncate()
                    handle.flush()
                    os.fsync(handle.fileno())
                except OSError:
                    _LOG.warning('Could not roll back a failed remote recording write')
                raise

    def chunk(self, key, run_id, data):
        _schema(data, 'sequence', 'video_base64')
        sequence = _integer(data['sequence'], 1, _MAX_CHUNKS)
        video = _media(data['video_base64'], _MAX_CHUNK_BYTES)
        digest = _digest(video)
        with self._guard:
            run = self._owned(key, run_id)
        _check(run.chunk_lock.acquire(blocking=False), 409, 'operation_in_progress')
        try:
            with self._guard:
                self._owned(key, run_id)
                saved = len(run.chunk_digests)
                if sequence <= saved:
                    _check(run.chunk_digests[sequence - 1] == digest, 409, 'sequence_conflict')
                    return {'run': run.view()}
                _check(run.state == 'recording', 409, 'run_not_recording')
                _check(sequence == saved + 1, 409, 'sequence_conflict')
                _check(saved or video.startswith(b'\x1a\x45\xdf\xa3'))
                if (run.bytes_saved + len(video) > _MAX_RECORDING_BYTES
                        or run.archive_at_start + run.bytes_saved + len(video) > _MAX_ARCHIVE_BYTES):
                    self._request_stop(run, 'recording_size_limit')
                    raise RemoteError(413, 'capture_limit')
            try:
                self._append(run, video)
            except OSError:
                with self._guard:
                    self._request_stop(run, 'recording_write_failed', failed=True)
                raise RemoteError(503, 'recording_unavailable') from None
            with self._guard:
                run.chunk_digests.append(digest)
                run.bytes_saved += len(video)
                run.media_until = self._clock() + _LEASE_SECONDS
                self._authorized(key)
                return {'run': run.view()}
        finally:
            run.chunk_lock.release()

    def frame(self, key, run_id, data):
        _schema(data, 'sequence', 'browser_media_time', 'source_width', 'source_height',
                'width', 'height', 'image_jpeg_base64')
        with self._guard:
            run = self._owned(key, run_id)
        image = _media(data['image_jpeg_base64'], _MAX_JPEG_BYTES)
        identity = run.identity()
        request = {**data, 'schema_version': 1, 'input_sha256': _digest(image),
                   **{name: identity[name] for name in
                      ('run_id', 'session_id', 'source_epoch', 'segment_run_id', 'segment_revision')}}
        try:
            request = validate_request(request)
            fingerprint = sha256_json(request)
        except LiveProtocolError:
            raise RemoteError(422, 'invalid_request') from None
        sequence = request['sequence']
        _check(run.frame_lock.acquire(blocking=False), 409, 'operation_in_progress')
        try:
            with self._guard:
                self._owned(key, run_id)
                if run.last_frame and sequence == run.frames_analysed:
                    _check(run.last_frame[0] == fingerprint, 409, 'sequence_conflict')
                    return {'run': run.view(), 'sequence': sequence, 'frame': run.last_frame[1]}
                _check(run.state == 'recording', 409, 'run_not_recording')
                _check(run.analysis_status == 'running', 409, 'analysis_unavailable')
                _check(sequence == run.frames_analysed + 1, 409, 'sequence_conflict')
            try:
                result = run.worker.process(request)
                frame = result['frame']
            except LiveProtocolError as error:
                if error.code in {'live_request_conflict', 'live_sequence_conflict'}:
                    raise RemoteError(409, 'sequence_conflict') from None
                with self._guard:
                    self._fail_analysis(run)
                _LOG.warning('Remote frame analysis failed (protocol error)')
                raise RemoteError(409, 'analysis_unavailable') from None
            except Exception:
                with self._guard:
                    self._fail_analysis(run)
                _LOG.warning('Remote frame analysis failed (worker error)')
                raise RemoteError(409, 'analysis_unavailable') from None
            with self._guard:
                self._owned(key, run_id)
                _check(run.state == 'recording', 409, 'run_not_recording')
                if run.prepared and run.study_status == 'active' and not self._persistence.submit_frame(frame):
                    run.study_status = 'failed'
                    run.study_reason = 'study_frame_persistence_failed'
                public = {name: frame[name] for name in (
                    'session_id', 'frame_id', 'image_jpeg_base64', 'objects',
                    'timestamp', 'inference_ms', 'inference_fps',
                ) if name in frame}
                public['sequence'] = sequence
                run.frames_analysed += 1
                run.last_frame = (fingerprint, public)
                return {'run': run.view(), 'sequence': sequence, 'frame': public}
        finally:
            run.frame_lock.release()

    def _start_run(self, run):
        try:
            camera_id = run.invite.camera_id
            if camera_id is not None:
                self._camera(camera_id)
            self._root.mkdir(mode=0o700, parents=True, exist_ok=True)
            run.archive_at_start = self._archive_size()
            _check(run.archive_at_start < _MAX_ARCHIVE_BYTES, 409, 'capture_limit')
            worker = self._worker_factory()
            with self._guard:
                self._expire_run(run, self._clock())
                if run.state != 'starting':
                    return
                run.worker = worker
            runtime = worker.start(run.identity())['runtime']
            _check(runtime.get('device') == 'cpu' and runtime.get('requested_device') == 'cpu'
                   and runtime.get('runtime_backend') == 'openvino'
                   and runtime.get('execution_provider') == 'OpenVINOCPU'
                   and runtime.get('fallback_reason') is None, 503, 'worker_unavailable')
            with self._guard:
                self._expire_run(run, self._clock())
                if run.state != 'starting':
                    return
            if camera_id is not None:
                self._persistence.prepare_browser_capture(
                    camera_id, weights_path=worker.weights_path,
                    model_sha256=worker.model_sha256, model_profile=worker.model_profile,
                )
            with self._guard:
                run.prepared = camera_id is not None
                self._expire_run(run, self._clock())
                if run.state == 'starting':
                    run.state = 'recording'
                    run.recording_status = 'recording'
                    run.analysis_status = 'running'
                    if run.prepared:
                        run.study_status = 'active'
                    run.media_until = self._clock() + _LEASE_SECONDS
                elif run.prepared and run.study_status == 'pending':
                    run.study_status = 'closing'
        except RemoteError as error:
            with self._guard:
                self._request_stop(run, error.code, failed=True)
        except CaptureRegistrationError:
            with self._guard:
                self._request_stop(run, 'persistence_failed', failed=True)
        except Exception:
            _LOG.exception('Remote worker startup failed')
            with self._guard:
                self._request_stop(run, 'analysis_worker_failed', failed=True)

    def _finish_recording(self, run):
        staging = self._stage(run.id)
        if not _regular_file(staging) or staging.stat().st_size == 0:
            return 'unavailable'
        expected = run.closing_request == (len(run.chunk_digests), True) and not run.failed
        complete = expected and staging.stat().st_size == run.bytes_saved and self._probe(staging)
        staging.replace(self._path(run.id, partial=not complete))
        return 'complete' if complete else 'partial'

    def _publish_recording(self, run):
        if run.recording_status not in ('pending', 'recording'):
            return True
        if not run.chunk_lock.acquire(blocking=False):
            return False
        try:
            try:
                recording = self._finish_recording(run)
            except Exception:
                _LOG.warning('Could not finalize the remote recording')
                recording = 'unavailable'
                with self._guard:
                    run.failed = True
                    run.reason = run.reason or 'recording_finalize_failed'
            with self._guard:
                run.recording_status = recording
                if recording != 'complete' and run.reason is None:
                    run.reason = 'recording_incomplete'
            return True
        finally:
            run.chunk_lock.release()

    def _finish_run(self, run):
        # An archive may be ready while the analysis slot is still fenced.
        if not self._publish_recording(run) or not run.frame_lock.acquire(blocking=False):
            return
        try:
            if run.worker and run.worker.close(run.reason or run.analysis_reason or 'stopped').get('completed') is not True:
                return
            with self._guard:
                if run.analysis_status != 'failed':
                    run.analysis_status = 'stopped'
            if run.prepared:
                if not run.close_enqueued:
                    run.close_enqueued = self._persistence.end_session(
                        run.session_id, run.study_reason or run.reason or 'stopped')
                close = self._persistence.snapshot().get('session_close', {})
                matching = close.get('session_id') == run.session_id
                if not matching or close.get('state') != 'journaled':
                    if matching and close.get('state') == 'error':
                        with self._guard:
                            run.study_status = 'failed'
                            run.study_reason = run.study_reason or 'study_session_close_failed'
                    return
                with self._guard:
                    if run.study_reason is None or run.study_reason == 'study_session_close_failed':
                        run.study_status = 'journaled'
                        run.study_reason = None
            with self._guard:
                if run.study_status == 'pending':
                    run.study_status = 'failed'
                    run.study_reason = run.reason or 'study_capture_not_started'
                run.state = 'failed' if run.failed else 'stopped'
                run.last_frame = None
                run.worker = None
                self._active = None
        finally:
            run.frame_lock.release()

    def _manage(self):
        # A single lifecycle thread settles startup before checking child exit.
        # A cancellation acknowledgement alone is never slot-release evidence.
        while True:
            with self._guard:
                run = self._active
                if self._closing and run is None:
                    return
                if run:
                    self._expire_run(run, self._clock())
                    state = run.state
            if run:
                try:
                    if state == 'starting':
                        self._start_run(run)
                    elif state == 'stopping':
                        self._finish_run(run)
                except Exception:
                    _LOG.exception('Remote capture lifecycle operation failed')
                    with self._guard:
                        self._request_stop(run, 'capture_unavailable', failed=True)
            self._wake.wait(.25)
            self._wake.clear()


_HEADERS = {'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'}


class _RemoteRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def handle(request):
            try:
                response = await original(request)
            except RemoteError as error:
                response = JSONResponse({'detail': {'code': error.code, 'message': _MESSAGES[error.code]}},
                                        status_code=error.status)
            except HTTPException as error:
                code = 'local_access_required' if error.status_code == 403 else 'invalid_request'
                response = JSONResponse({'detail': {'code': code, 'message': _MESSAGES[code]}},
                                        status_code=error.status_code)
            for name, value in _HEADERS.items():
                response.headers[name] = value
            return response

        return handle


def _json_pairs(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError('duplicate key')
        value[key] = item
    return value


async def _body(request, media_limit=0):
    _check(request.headers.get('content-type', '').split(';', 1)[0].strip().lower() == 'application/json'
           and request.headers.get('content-encoding', 'identity').lower() == 'identity',
           415, 'content_type_required')
    limit = 4096 + 4 * ((media_limit + 2) // 3)
    length = request.headers.get('content-length')
    if length is not None:
        _check(length.isascii() and length.isdecimal() and len(length) <= 12)
        _check(int(length) <= limit, 413, 'request_too_large')
    data = bytearray()
    try:
        async with asyncio.timeout(10):
            async for block in request.stream():
                _check(len(data) + len(block) <= limit, 413, 'request_too_large')
                data.extend(block)
    except TimeoutError:
        raise RemoteError(408, 'request_timeout') from None
    try:
        value = json.loads(data, object_pairs_hook=_json_pairs)
        json.dumps(value, allow_nan=False)
    except (ValueError, RecursionError):
        raise RemoteError(422, 'invalid_request') from None
    _check(type(value) is dict)
    return value


def create_remote_routers(service, require_local):
    guest = APIRouter(prefix='/api/remote', route_class=_RemoteRoute)
    admin = APIRouter(prefix='/api/remote-admin', route_class=_RemoteRoute, dependencies=[Depends(require_local)])

    async def auth(request: Request):
        auth_headers = request.headers.getlist('authorization')
        _check(len(auth_headers) == 1, 401, 'unauthorized')
        return await run_in_threadpool(service.authenticate, auth_headers[0])

    @admin.post('/invites', status_code=201)
    async def invite(request: Request):
        return await run_in_threadpool(service.create_invite, await _body(request))

    @admin.get('/invites')
    def list_invites():
        return service.list_invites()

    @admin.delete('/invites/{invite_id}')
    def revoke(invite_id: str):
        return service.revoke(invite_id)

    @admin.get('/runs/{run_id}/recording')
    def recording(run_id: str):
        path = service.recording_path(run_id)
        return FileResponse(path, filename=path.name, media_type='video/webm')

    @guest.post('/redeem')
    async def redeem(request: Request):
        return await run_in_threadpool(service.redeem, await _body(request))

    @guest.post('/start', status_code=202)
    async def start(request: Request, key: str = Depends(auth)):
        return await run_in_threadpool(service.start, key, await _body(request))

    @guest.get('/runs/{run_id}')
    def status(run_id: str, key: str = Depends(auth)):
        return service.status(key, run_id)

    @guest.post('/runs/{run_id}/lease')
    async def lease(run_id: str, request: Request, key: str = Depends(auth)):
        return await run_in_threadpool(service.lease, key, run_id, await _body(request))

    @guest.post('/runs/{run_id}/frame')
    async def frame(run_id: str, request: Request, key: str = Depends(auth)):
        return await run_in_threadpool(service.frame, key, run_id, await _body(request, _MAX_JPEG_BYTES))

    @guest.post('/runs/{run_id}/chunk')
    async def chunk(run_id: str, request: Request, key: str = Depends(auth)):
        return await run_in_threadpool(service.chunk, key, run_id, await _body(request, _MAX_CHUNK_BYTES))

    @guest.post('/runs/{run_id}/stop', status_code=202)
    async def stop(run_id: str, request: Request, key: str = Depends(auth)):
        return await run_in_threadpool(service.stop, key, run_id, await _body(request))

    return guest, admin
