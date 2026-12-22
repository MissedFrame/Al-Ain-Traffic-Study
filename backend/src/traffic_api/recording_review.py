"""Bounded Review playback for a completed, retained recording."""

from bisect import bisect_left, bisect_right
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
from io import BytesIO
import json
from operator import attrgetter
from pathlib import Path
import re
from threading import Lock
from time import monotonic
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from traffic_api.prototype_run_controller import PrototypeRunError
from traffic_api.recording_measurements import (
    _LABELS,
    _MAX_TRACKS_PER_FRAME,
    RecordingMeasurementCancelled,
    _file_identity,
    _handle_signature,
    _open_signature,
    _owned_directory,
    _projection,
    _require,
    _uncancelled,
    _verify_closed,
)
from traffic_api.recording_report import recording_facts
from traffic_api.recording_storage import worker_path


_WINDOW_SECONDS = 4
_MAX_WINDOW = 100_000_000
_MAX_FRAMES = 512
_MAX_WINDOW_OBJECTS = 32_000
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_MAX_FRAME_BYTES = 2 * 1024 * 1024
# Sparse read-only index over the original sealed projection. Chunks never
# split a frame, and only the chunk directory and track anchors stay in RAM.
_CHUNK_FRAMES = 128
_CHUNK_BYTES = _MAX_FRAME_BYTES
_MAX_CHUNKS = 131_072
_MAX_SAFE_INTEGER = (1 << 53) - 1
_PRIVATE_HEADERS = {'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'}


def _uuid(value):
    try:
        if str(UUID(value)) == value:
            return value
    except (TypeError, ValueError, AttributeError):
        pass
    raise PrototypeRunError(404, 'recording_tracking_not_found')


def _response(payload):
    result = JSONResponse(payload, headers=_PRIVATE_HEADERS)
    if len(result.body) > _MAX_RESPONSE_BYTES:
        raise PrototypeRunError(413, 'recording_tracking_window_too_large')
    return result


def _timeline_key(path):
    signature = _file_identity(path)
    return path, signature, _open_signature(path, signature)


def _within_integer(value):
    return type(value) is int and -_MAX_SAFE_INTEGER <= value <= _MAX_SAFE_INTEGER


def _admitted_objects(rows, tracks, frame_id):
    _require(type(rows) is list and len(rows) <= _MAX_TRACKS_PER_FRAME, 'Malformed compact trajectory observations')
    seen = set()
    for source, label, box, confirmed, observed in rows:
        _require(type(source) is int and 0 < source <= _MAX_SAFE_INTEGER and source not in seen
                 and isinstance(label, str) and label in _LABELS
                 and type(confirmed) is bool and type(observed) is bool and type(box) is list
                 and len(box) == 4 and all(type(value) in (int, float) and 0 <= value <= 1 for value in box)
                 and box[0] <= box[2] and box[1] <= box[3], 'Malformed compact trajectory observation')
        seen.add(source)
        if confirmed:
            track = tracks.get(source)
            _require(track is not None and track['first_frame_id'] <= frame_id <= track['last_frame_id'],
                     'Compact trajectory contains a conflicting durable track')
            if observed and box[0] < box[2] and box[1] < box[3]:
                yield source, label, box


@dataclass(frozen=True, slots=True)
class _Chunk:
    first_index: int
    first_pts: int
    last_pts: int
    offset: int
    length: int
    sha256: bytes

    def read(self, stream):
        stream.seek(self.offset)
        block = stream.read(self.length)
        _require(len(block) == self.length and hashlib.sha256(block).digest() == self.sha256,
                 'Playback chunk no longer matches the admitted projection')
        return BytesIO(block)


@dataclass(frozen=True)
class _ReviewIndex:
    binding: dict
    guard: tuple
    handle: list
    chunks: tuple[_Chunk, ...]
    targets: dict

    @contextmanager
    def _stream(self):
        # Each request owns its file position, including when another run
        # replaces the controller's cached index. Never rewrite the evidence.
        signature, compact = self.guard[-2:]
        try:
            _owned_directory(compact.parent)
            _require(_file_identity(compact) == signature, 'Playback projection changed')
            with compact.open('rb') as stream:
                _require(_handle_signature(stream, signature) == self.handle, 'Playback projection changed')
                yield stream
                _require(_handle_signature(stream, signature) == self.handle, 'Playback projection changed')
            _require(_file_identity(compact) == signature, 'Playback projection changed')
        except PrototypeRunError:
            raise
        except OSError as error:
            raise PrototypeRunError(503, 'recording_tracking_storage_unavailable') from error
        except ValueError as error:
            raise PrototypeRunError(409, 'recording_tracking_evidence_conflict') from error

    @staticmethod
    def frame(index, pts, objects, source_id=None):
        return {
            'frame_id': index + 1,
            'pts': pts,
            'objects': [
                {'source_track_id': source, 'label': label, 'box': box}
                for source, label, box, confirmed, observed in objects
                if confirmed and observed and box[0] < box[2] and box[1] < box[3]
                and (source_id is None or source_id == source)
            ],
        }

    def window(self, number):
        numerator, denominator = self.binding['time_base_num'], self.binding['time_base_den']
        zero = self.binding['media_zero_pts']

        def boundary(bucket):
            return zero + (bucket * _WINDOW_SECONDS * denominator + numerator - 1) // numerator

        start, end = boundary(number), boundary(number + 1)
        first = bisect_left(self.chunks, start, key=attrgetter('last_pts'))
        stop = bisect_left(self.chunks, end, lo=first, key=attrgetter('first_pts'))
        frames, count = [], 0
        with self._stream() as stream:
            for chunk_index in range(first, stop):
                chunk = self.chunks[chunk_index]
                for index, row in enumerate(chunk.read(stream), chunk.first_index):
                    pts, _, _, objects = json.loads(row)
                    if pts < start:
                        continue
                    if pts >= end:
                        break
                    frame = self.frame(index, pts, objects)
                    count += len(frame['objects'])
                    if len(frames) >= _MAX_FRAMES or count > _MAX_WINDOW_OBJECTS:
                        raise PrototypeRunError(413, 'recording_tracking_window_too_large')
                    frames.append(frame)
        return _response({**self.binding, 'window': number, 'frames': frames})

    def target(self, track_id):
        target = self.targets.get(track_id)
        if target is None:
            raise PrototypeRunError(404, 'recording_tracking_target_not_found')
        source_id, index = target
        if index is None:
            raise PrototypeRunError(409, 'recording_tracking_target_observation_unavailable')
        chunk = self.chunks[bisect_right(self.chunks, index, key=attrgetter('first_index')) - 1]
        with self._stream() as stream:
            lines = chunk.read(stream)
            for _ in range(index - chunk.first_index):
                lines.readline()
            pts, _, _, objects = json.loads(lines.readline())
        return _response({**self.binding, 'track_id': track_id, 'source_track_id': source_id,
                          'frame': self.frame(index, pts, objects, source_id)})


def _read_index(compact, source, status, tracks, timeline, guard, cancelled):
    signature = _file_identity(compact)
    if not 0 < signature[2] <= _MAX_CHUNKS * _CHUNK_BYTES or status['accepted_frames'] > _MAX_CHUNKS * _CHUNK_FRAMES:
        raise PrototypeRunError(413, 'recording_tracking_index_too_large')
    _require(source['run_id'] == status['run_id'] and source['source_epoch'] == status['source_epoch']
             and source['input_sha256'] == status['input_sha256']
             and source['frames'] == status['accepted_frames'] and source['tracks'] == len(tracks)
             and source['first_pts'] == status['first_pts']
             and source['time_base_num'] == timeline['time_base_num'] == status['time_base_num']
             and source['time_base_den'] == timeline['time_base_den'] == status['time_base_den']
             and source['source_width'] == timeline['width'] and source['source_height'] == timeline['height']
             and timeline['method'] == 'retained_stream_start'
             and timeline['input_sha256'] == status['input_sha256']
             and _within_integer(timeline['media_zero_pts']), 'Compact trajectory conflicts with the retained media clock')
    binding = {'schema_version': 1, **{key: status[key] for key in (
        'run_id', 'session_id', 'run_manifest_sha256', 'input_sha256', 'source_epoch')},
        **{key: timeline[key] for key in ('time_base_num', 'time_base_den', 'media_zero_pts', 'width', 'height')},
        'trajectory_sha256': source['trajectory_sha256']}
    chunks = []
    representatives = {}
    zero = timeline['media_zero_pts']
    previous_elapsed = -1
    previous_pts = first_pts = None
    offset = chunk_start = index = first_index = 0
    digest, chunk_hash = hashlib.sha256(), hashlib.sha256()
    with compact.open('rb') as stream:
        handle = _handle_signature(stream, signature)
        while data := stream.readline(_MAX_FRAME_BYTES + 1):
            _require(len(data) <= _MAX_FRAME_BYTES and data.endswith(b'\n') and index < source['frames'],
                     'Compact trajectory records exceed their bounds')
            if index - first_index >= _CHUNK_FRAMES or offset - chunk_start + len(data) > _CHUNK_BYTES:
                chunks.append(_Chunk(first_index, first_pts, previous_pts, chunk_start,
                                     offset - chunk_start, chunk_hash.digest()))
                if len(chunks) >= _MAX_CHUNKS:
                    raise PrototypeRunError(413, 'recording_tracking_index_too_large')
                first_index, chunk_start, chunk_hash = index, offset, hashlib.sha256()
            if index == first_index:
                _uncancelled(cancelled)
            native_pts, elapsed, ended, objects = json.loads(data)
            _require(_within_integer(native_pts) and _within_integer(native_pts - zero)
                     and type(elapsed) is int and elapsed > previous_elapsed
                     and (native_pts > previous_pts if index else native_pts == source['first_pts'] and elapsed == 0)
                     and isinstance(ended, list), 'Compact trajectory presentation order changed')
            if index == first_index:
                first_pts = native_pts
            for track_id, _, _ in _admitted_objects(objects, tracks, index + 1):
                track = tracks[track_id]
                if native_pts < zero:
                    continue
                # Keep a visible observation near the middle of each durable track.
                distance = abs(2 * (index + 1) - track['first_frame_id'] - track['last_frame_id'])
                current = representatives.get(track_id)
                if current is None or distance < current[0]:
                    representatives[track_id] = (distance, index)
            previous_elapsed, previous_pts = elapsed, native_pts
            digest.update(data)
            chunk_hash.update(data)
            offset += len(data)
            index += 1
        _require(_handle_signature(stream, signature) == handle, 'Compact trajectory changed while being read')
    _require(_file_identity(compact) == signature and offset == signature[2]
             and digest.hexdigest() == source['trajectory_sha256'],
             'Compact trajectory does not match its sealed receipt')
    _require(index == source['frames'] and previous_pts == source['last_pts']
             and previous_elapsed == source['last_elapsed_us'], 'Compact trajectory lost analyzed frames')
    _uncancelled(cancelled)
    chunks.append(_Chunk(first_index, first_pts, previous_pts, chunk_start, offset - chunk_start, chunk_hash.digest()))
    targets = {track['track_id']: (source_id, representatives.get(source_id, (None, None))[1])
               for source_id, track in tracks.items()}
    return _ReviewIndex(binding, (*guard, signature, compact), handle, tuple(chunks), targets)


class RecordingReview:
    def __init__(self, *, controller, session_factory, project_root):
        self._controller = controller
        self._sessions = session_factory
        self._project_root = Path(project_root)
        self._lock = Lock()
        self._index = None

    def _cached(self, guard):
        current = self._index
        if (current is not None and current.guard[:-2] == guard
                and _file_identity(current.guard[-1]) == current.guard[-2]):
            return current
        return None

    def _read(self, run_id, track_id=None, *, preparation_cancelled=None):
        locked = False
        try:
            run = self._controller.resolve_recording_report(run_id)
            item = self._controller.recording_imports.get(run['input_id'])
            _require(item is not None and item.input_sha256 == run['input_sha256'],
                     'Imported recording identity changed')
            timeline = item.timeline_binding()
            directory = self._controller.private_root / 'runs' / run_id
            _owned_directory(directory)
            guard = (run_id, run['final_status_sha256'], timeline['metadata_sha256'],
                     _timeline_key(worker_path(directory)), _timeline_key(directory / 'retained-input.mp4'))
            current = self._cached(guard)
            if current is not None:
                return current
            locked = self._lock.acquire(blocking=False)
            if not locked and preparation_cancelled is not None:
                deadline = monotonic() + 30
                while not locked and monotonic() < deadline:
                    _uncancelled(preparation_cancelled)
                    locked = self._lock.acquire(timeout=.1)
            if not locked:
                raise PrototypeRunError(503, 'recording_tracking_index_preparing')
            current = self._cached(guard)
            if current is not None:
                return current
            self._index = None
            facts = recording_facts(self._sessions, run, include_reference=True)
            references = facts['reference_tracks']
            if track_id is not None and not any(track['track_id'] == track_id for track in references):
                raise PrototypeRunError(404, 'recording_tracking_target_not_found')
            admitted = {**run, 'durable_last_frame_id': facts['summary']['last_frame_id'],
                        'durable_session_closed': True}
            status, ready, tracks, receipts = _verify_closed(directory, admitted, references)
            cache = self._project_root / 'data' / 'recording-reports' / run_id / 'trajectory-cache'
            try:
                _owned_directory(cache)
            except FileNotFoundError:
                raise PrototypeRunError(409, 'recording_tracking_index_unprepared') from None

            def cancelled():
                return (getattr(self._controller, '_closing', False)
                        or preparation_cancelled is not None and preparation_cancelled())

            compact, source = _projection(directory, cache, status, ready, tracks, receipts, cancelled, allow_build=False)
            if compact is None:
                raise PrototypeRunError(409, 'recording_tracking_index_unprepared')
            index = _read_index(compact, source, status, tracks, timeline, guard, cancelled)
            _require(_timeline_key(worker_path(directory)) == guard[-2]
                     and _timeline_key(directory / 'retained-input.mp4') == guard[-1],
                     'Retained recording identity changed during indexing')
            self._index = index
            return index
        except PrototypeRunError:
            raise
        except RecordingMeasurementCancelled as error:
            raise PrototypeRunError(503, 'recording_tracking_index_preparing') from error
        except (OSError, SQLAlchemyError) as error:
            raise PrototypeRunError(503, 'recording_tracking_storage_unavailable') from error
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError) as error:
            raise PrototypeRunError(409, 'recording_tracking_evidence_conflict') from error
        finally:
            if locked:
                self._lock.release()

    def window(self, run_id, number):
        return self._read(run_id).window(number)

    def target(self, run_id, track_id):
        return self._read(run_id, track_id).target(track_id)

    def prepare(self, run_id, *, cancelled):
        """Verify the completed run's sealed playback projection before publication."""
        self._read(run_id, preparation_cancelled=cancelled)


class _ReviewRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def handler(request):
            try:
                return await handle(request)
            except PrototypeRunError as error:
                return JSONResponse({'detail': {'code': error.code}}, status_code=error.status_code,
                                    headers=_PRIVATE_HEADERS)

        return handler


def create_recording_review_router(*, controller, session_factory, project_root, require_read, review=None):
    if review is None:
        review = RecordingReview(controller=controller, session_factory=session_factory, project_root=project_root)
    router = APIRouter(prefix='/api/prototype/runs/{run_id}', dependencies=[Depends(require_read)],
                       route_class=_ReviewRoute)

    @router.get('/tracking-window')
    async def window(run_id: str, request: Request):
        values = request.query_params.multi_items()
        if (len(values) != 1 or values[0][0] != 'window'
                or re.fullmatch(r'(?:0|[1-9][0-9]{0,8})', values[0][1]) is None
                or int(values[0][1]) > _MAX_WINDOW):
            raise PrototypeRunError(422, 'recording_tracking_window_invalid')
        return await run_in_threadpool(review.window, _uuid(run_id), int(values[0][1]))

    @router.get('/tracking-target/{track_id}')
    async def target(run_id: str, track_id: str):
        return await run_in_threadpool(review.target, _uuid(run_id), _uuid(track_id))

    return router
