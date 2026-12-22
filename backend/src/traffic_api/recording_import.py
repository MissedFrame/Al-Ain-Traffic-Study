"""Owner-only import of immutable local recordings into a managed Studio store."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from fractions import Fraction
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
from threading import Lock
from typing import Callable
from urllib.parse import unquote_to_bytes
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from traffic_api.recording_catalog import ImportCatalog


MAX_RECORDING_BYTES = 5_000_000_000
RECORDING_UPLOAD_TIMEOUT_SECONDS = 30 * 60
MAX_ENCODED_RECORDING_NAME = 3000
# Match the native worker's cap on one decoded BGR24 frame.
_MAX_DECODED_FRAME_BYTES = 32 * 1024 * 1024
_MAX_MANIFEST_BYTES = 8 * 1024
_MAX_BROWSER_INTEGER = 2**53 - 1
_IMPORT_ID = re.compile(r'import-[0-9a-f]{32}\Z')
_DIGEST = re.compile(r'[0-9a-f]{64}\Z')
_ORIGIN = datetime(2000, 1, 1, tzinfo=timezone.utc)


class RecordingImportError(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


def _json_bytes(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def _is_owned_item(path: Path, *, directory: bool = False) -> bool:
    try:
        status = path.lstat()
    except OSError:
        return False
    expected_type = stat.S_ISDIR if directory else stat.S_ISREG
    return (expected_type(status.st_mode)
            and not getattr(status, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _valid_label(value) -> bool:
    return (isinstance(value, str) and 1 <= len(value) <= 240 and value.isprintable()
            and value == value.strip() and not any(separator in value for separator in '/\\:')
            and value.lower().endswith('.mp4'))


def _header_label(value: str) -> str:
    if (len(value) > MAX_ENCODED_RECORDING_NAME or not value.isascii()
            or re.search(r'%(?![0-9A-Fa-f]{2})', value)):
        raise RecordingImportError(422, 'invalid_recording_name')
    try:
        label = unquote_to_bytes(value).decode('utf-8')
    except UnicodeError:
        raise RecordingImportError(422, 'invalid_recording_name') from None
    if not _valid_label(label):
        raise RecordingImportError(422, 'invalid_recording_name')
    return label


def _valid_timeline(timeline) -> bool:
    if not isinstance(timeline, dict) or set(timeline) != {
        'media_zero_pts', 'time_base_num', 'time_base_den', 'width', 'height',
    }:
        return False
    if any(type(value) is not int for value in timeline.values()):
        return False
    width, height = timeline['width'], timeline['height']
    num, den = timeline['time_base_num'], timeline['time_base_den']
    return (1 <= width <= 8192 and 1 <= height <= 8192
            and width * height * 3 <= _MAX_DECODED_FRAME_BYTES
            and abs(timeline['media_zero_pts']) <= _MAX_BROWSER_INTEGER
            and 1 <= num <= _MAX_BROWSER_INTEGER and 1 <= den <= _MAX_BROWSER_INTEGER
            and math.gcd(num, den) == 1)


@dataclass(frozen=True)
class ImportedRecording:
    input_id: str
    label: str
    path: Path
    input_sha256: str
    size_bytes: int
    created_at: datetime
    duration_seconds: float | None
    media_zero_pts: int
    time_base_num: int
    time_base_den: int
    width: int
    height: int
    origin: datetime = _ORIGIN
    origin_kind: str = 'test'

    @property
    def metadata_sha256(self) -> str:
        return hashlib.sha256(_json_bytes(self._source_timeline())).hexdigest()

    def _source_timeline(self) -> dict:
        return {'input_sha256': self.input_sha256, 'media_zero_pts': self.media_zero_pts,
                'time_base_num': self.time_base_num, 'time_base_den': self.time_base_den,
                'width': self.width, 'height': self.height, 'method': 'retained_stream_start'}

    def timeline_binding(self) -> dict:
        return {**self._source_timeline(), 'metadata_sha256': self.metadata_sha256}

    def public_view(self) -> dict:
        return {'input_id': self.input_id, 'label': self.label, 'input_sha256': self.input_sha256,
                'origin': self.origin.isoformat().replace('+00:00', 'Z'), 'origin_kind': self.origin_kind,
                'size_bytes': self.size_bytes, 'duration_seconds': self.duration_seconds,
                'width': self.width, 'height': self.height}


class RecordingImportStore:
    def __init__(self, root: Path, ffprobe: Path, *, max_bytes: int = MAX_RECORDING_BYTES):
        if type(max_bytes) is not int or not 1 <= max_bytes <= MAX_RECORDING_BYTES:
            raise ValueError('Invalid recording import size limit')
        self.root = Path(root).resolve()
        self.ffprobe = Path(ffprobe).resolve()
        self.max_bytes = max_bytes
        self._upload = Lock()
        self._catalog = ImportCatalog()

    def _probe(self, path: Path) -> tuple[dict, float | None]:
        try:
            with path.open('rb') as stream:
                header = stream.read(12)
            if len(header) != 12 or header[4:8] != b'ftyp':
                raise RecordingImportError(422, 'invalid_mp4_recording')
            result = subprocess.run(
                [str(self.ffprobe), '-v', 'error', '-max_alloc', '67108864', '-protocol_whitelist', 'file,pipe',
                 '-f', 'mov', '-enable_drefs', '0', '-select_streams', 'v:0', '-show_entries',
                 'format=duration:stream=codec_name,width,height,time_base,start_pts:stream_side_data=rotation',
                 '-of', 'json', str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, timeout=20,
                check=False, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except subprocess.TimeoutExpired:
            raise RecordingImportError(422, 'recording_probe_timed_out') from None
        except OSError:
            raise RecordingImportError(503, 'recording_probe_unavailable') from None
        if result.returncode or len(result.stdout) > _MAX_MANIFEST_BYTES:
            raise RecordingImportError(422, 'invalid_mp4_recording')
        try:
            payload = json.loads(result.stdout)
            stream, = payload['streams']
            if stream['codec_name'] not in {'h264', 'av1'}:
                raise RecordingImportError(422, 'unsupported_recording_codec')
            if any(entry.get('rotation', 0) != 0 for entry in stream.get('side_data_list', [])):
                raise RecordingImportError(422, 'unsupported_recording_rotation')
            tb = Fraction(stream['time_base'])
            timeline = {'media_zero_pts': stream['start_pts'], 'time_base_num': tb.numerator,
                        'time_base_den': tb.denominator, 'width': stream['width'], 'height': stream['height']}
            if not _valid_timeline(timeline):
                raise RecordingImportError(422, 'recording_timeline_unavailable')
            raw_duration = payload.get('format', {}).get('duration')
            duration = None if raw_duration in (None, 'N/A') else float(raw_duration)
            if duration is not None and (not math.isfinite(duration) or duration <= 0):
                raise RecordingImportError(422, 'recording_timeline_unavailable')
            return timeline, duration
        except (ValueError, TypeError, KeyError, ZeroDivisionError, OverflowError, AttributeError):
            raise RecordingImportError(422, 'recording_timeline_unavailable') from None

    def _publish(self, directory: Path, input_id: str, label: str, digest: str, size: int,
                 timeline: dict, duration: float | None) -> ImportedRecording:
        target = self.root / input_id
        recording = ImportedRecording(input_id, label, target / 'source.mp4', digest, size,
                                      datetime.now(timezone.utc), duration, **timeline)
        manifest = {'version': 1, 'input_id': input_id, 'label': label, 'size_bytes': size,
                    'input_sha256': digest, 'created_at': recording.created_at.isoformat(),
                    'timeline': timeline, 'duration_seconds': duration,
                    'metadata_sha256': recording.metadata_sha256}
        with (directory / 'manifest.json').open('xb') as handle:
            handle.write(_json_bytes(manifest))
            handle.flush()
            os.fsync(handle.fileno())
        directory.rename(target)
        self._catalog.invalidate()
        return recording

    async def upload(self, request: Request, *, label: str, length: int | None) -> ImportedRecording:
        if not _valid_label(label):
            raise RecordingImportError(422, 'invalid_recording_name')
        if length is not None and length > self.max_bytes:
            raise RecordingImportError(413, 'recording_too_large')
        if not self._upload.acquire(blocking=False):
            raise RecordingImportError(409, 'recording_import_busy')
        input_id = 'import-' + uuid4().hex
        directory = self.root / ('.staging-' + input_id)
        path = directory / 'source.mp4'
        staged = False
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            directory.mkdir()
            staged = True
            sha = hashlib.sha256()
            size = 0
            with path.open('xb') as media:
                async with asyncio.timeout(RECORDING_UPLOAD_TIMEOUT_SECONDS):
                    async for block in request.stream():
                        if not block:
                            continue
                        size += len(block)
                        if size > self.max_bytes:
                            raise RecordingImportError(413, 'recording_too_large')
                        if await run_in_threadpool(media.write, block) != len(block):
                            raise OSError('Incomplete recording write')
                        sha.update(block)
                if not size or (length is not None and length != size):
                    raise RecordingImportError(422, 'incomplete_recording_upload')
                await run_in_threadpool(media.flush)
                await run_in_threadpool(os.fsync, media.fileno())
            timeline, duration = await run_in_threadpool(self._probe, path)
            recording = self._publish(directory, input_id, label, sha.hexdigest(), size, timeline, duration)
            staged = False
            return recording
        except (TimeoutError, ClientDisconnect):
            raise RecordingImportError(408, 'recording_upload_interrupted') from None
        except OSError:
            raise RecordingImportError(503, 'recording_store_unavailable') from None
        finally:
            try:
                if staged:
                    for filename in ('source.mp4', 'manifest.json'):
                        (directory / filename).unlink(missing_ok=True)
                    directory.rmdir()
            except OSError:
                # An interrupted staging directory never enters the catalog.
                pass
            finally:
                self._upload.release()

    def get(self, input_id: str) -> ImportedRecording | None:
        if not isinstance(input_id, str) or not _IMPORT_ID.fullmatch(input_id):
            return None
        directory = self.root / input_id
        source, metadata = directory / 'source.mp4', directory / 'manifest.json'
        if not (_is_owned_item(directory, directory=True) and _is_owned_item(source) and _is_owned_item(metadata)):
            return None
        try:
            with metadata.open('rb') as handle:
                raw = handle.read(_MAX_MANIFEST_BYTES + 1)
            if len(raw) > _MAX_MANIFEST_BYTES:
                return None
            value = json.loads(raw)
            size, digest, label, timeline, duration = (value[key] for key in (
                'size_bytes', 'input_sha256', 'label', 'timeline', 'duration_seconds'))
            if (type(value['version']) is not int or value['version'] != 1 or value['input_id'] != input_id
                    or type(size) is not int or not 1 <= size <= self.max_bytes or source.stat().st_size != size
                    or not isinstance(digest, str) or not _DIGEST.fullmatch(digest)
                    or not _valid_label(label) or not _valid_timeline(timeline)
                    or duration is not None and (type(duration) not in {int, float}
                                                 or not math.isfinite(duration) or duration <= 0)):
                return None
            created = datetime.fromisoformat(value['created_at'])
            if created.utcoffset() is None:
                return None
            item = ImportedRecording(input_id, label, source, digest, size, created, duration, **timeline)
            return item if item.metadata_sha256 == value['metadata_sha256'] else None
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            return None

    def list_inputs(self) -> tuple[ImportedRecording, ...]:
        if not _is_owned_item(self.root, directory=True):
            return ()
        return self._catalog.listing(self.root, self.get, _IMPORT_ID.fullmatch)

    def find_by_sha256(self, input_sha256: str) -> ImportedRecording | None:
        if (not isinstance(input_sha256, str) or not _DIGEST.fullmatch(input_sha256)
                or not _is_owned_item(self.root, directory=True)):
            return None
        return self._catalog.find(self.root, self.get, _IMPORT_ID.fullmatch, input_sha256)


def create_recording_import_router(store: RecordingImportStore, require_local,
                                   input_view: Callable[[ImportedRecording], dict] | None = None) -> APIRouter:
    router = APIRouter()

    @router.post('/api/prototype/inputs', status_code=201, dependencies=[Depends(require_local)])
    async def import_recording(request: Request):
        if request.headers.getlist('content-type') != ['video/mp4'] or request.headers.getlist('content-encoding') not in ([], ['identity']):
            raise HTTPException(415, detail={'code': 'mp4_body_required'})
        labels = request.headers.getlist('x-recording-name')
        lengths = request.headers.getlist('content-length')
        if len(labels) != 1 or len(lengths) > 1 or lengths and not re.fullmatch(r'[0-9]{1,15}', lengths[0]):
            raise HTTPException(422, detail={'code': 'invalid_recording_headers'})
        try:
            item = await store.upload(request, label=_header_label(labels[0]), length=int(lengths[0]) if lengths else None)
        except RecordingImportError as error:
            raise HTTPException(error.status, detail={'code': error.code}) from None
        return {'input': input_view(item) if input_view else item.public_view()}

    return router
