"""Bounded prototype file-run routes; trusted controller owns all execution."""
from __future__ import annotations

import json
import re
from email.utils import formatdate, parsedate_to_datetime
from uuid import UUID

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from traffic_api.operator_reviews import ReviewError
from traffic_api.prototype_run_controller import OwnedRecording, PrototypeRunError


_PRIVATE_HEADERS = {'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'}


class RecordingResponse(Response):
    """Bounded range response over the controller's already verified handle."""
    def __init__(self, recording: OwnedRecording, request: Request):
        self.recording = recording
        self._head = request.method == 'HEAD'
        self._start, self._length = 0, recording.size
        self._error_body = None
        headers = {**_PRIVATE_HEADERS, 'Accept-Ranges': 'bytes', 'ETag': f'"{recording.sha256}"',
                   'Last-Modified': formatdate(recording.mtime, usegmt=True),
                   'Content-Disposition': 'inline; filename="recording.mp4"'}
        status, error = 200, None
        ranges = request.headers.getlist('range')
        if ranges and self._if_range(request.headers.get('if-range'), recording, headers['ETag']):
            raw = ranges[0].strip() if len(ranges) == 1 else ''
            match = re.fullmatch(r'bytes=([0-9]*)-([0-9]*)', raw) if len(raw) <= 128 else None
            if not match or not any(match.groups()):
                status, error = 400, 'invalid_recording_range'
            else:
                first, last = match.groups()
                if first:
                    start = int(first)
                    end = int(last) if last else recording.size - 1
                    if last and end < start:
                        status, error = 400, 'invalid_recording_range'
                    elif start >= recording.size:
                        status, error = 416, 'recording_range_unsatisfiable'
                    else:
                        self._start, self._length = start, min(end, recording.size - 1) - start + 1
                        status = 206
                else:
                    suffix = int(last)
                    if suffix == 0:
                        status, error = 416, 'recording_range_unsatisfiable'
                    else:
                        self._length = min(suffix, recording.size)
                        self._start, status = recording.size - self._length, 206
        if status == 206:
            headers['Content-Range'] = f'bytes {self._start}-{self._start + self._length - 1}/{recording.size}'
        if status == 416:
            headers['Content-Range'] = f'bytes */{recording.size}'
        if error:
            self._error_body = json.dumps({'detail': {'code': error}}, separators=(',', ':')).encode('utf-8')
            super().__init__(self._error_body, status_code=status, media_type='application/json', headers=headers)
        else:
            super().__init__(b'', status_code=status, media_type='video/mp4', headers=headers)
            self.headers['Content-Length'] = str(self._length)

    @staticmethod
    def _if_range(value, recording, etag):
        if value is None or value == etag:
            return True
        try:
            date = parsedate_to_datetime(value)
            return date.tzinfo is not None and int(date.timestamp()) == int(recording.mtime)
        except (ValueError, TypeError, OverflowError):
            return False

    async def _send(self, send):
        if self._error_body is None and not self._head:
            try:
                await run_in_threadpool(self.recording.stream.seek, self._start)
            except (OSError, ValueError):
                error = JSONResponse({'detail': {'code': 'run_storage_unavailable'}}, status_code=503,
                                     headers=_PRIVATE_HEADERS)
                await send({'type': 'http.response.start', 'status': error.status_code, 'headers': error.raw_headers})
                await send({'type': 'http.response.body', 'body': error.body})
                return
        await send({'type': 'http.response.start', 'status': self.status_code, 'headers': self.raw_headers})
        if self._head:
            await send({'type': 'http.response.body', 'body': b''})
        elif self._error_body is not None:
            await send({'type': 'http.response.body', 'body': self._error_body})
        else:
            remaining = self._length
            while remaining:
                chunk = await run_in_threadpool(self.recording.stream.read, min(64 * 1024, remaining))
                if not chunk:
                    raise OSError('Verified recording ended before its declared length')
                remaining -= len(chunk)
                await send({'type': 'http.response.body', 'body': chunk, 'more_body': remaining > 0})

    async def __call__(self, scope, receive, send):
        try:
            async with anyio.create_task_group() as group:
                async def stream():
                    try:
                        await self._send(send)
                    finally:
                        group.cancel_scope.cancel()

                group.start_soon(stream)
                while True:
                    message = await receive()
                    if message['type'] == 'http.disconnect':
                        group.cancel_scope.cancel()
                        break
        finally:
            # Cancellation cannot abandon the response's file ownership.
            with anyio.CancelScope(shield=True):
                await run_in_threadpool(self.recording.stream.close)


class _RunRoute(APIRoute):
    async def handle(self, scope, receive, send):
        studio = self.path.endswith(('/recording', '/review-summary', '/tracking-history'))
        if not studio:
            return await super().handle(scope, receive, send)

        async def private_send(message):
            if message['type'] == 'http.response.start':
                message = {**message, 'headers': [(key, value) for key, value in message['headers']
                    if key.lower() not in (b'cache-control', b'x-content-type-options')] +
                    [(b'cache-control', b'private, no-store'), (b'x-content-type-options', b'nosniff')]}
            elif message['type'] == 'http.response.body' and scope['method'] == 'HEAD':
                message = {**message, 'body': b''}
            await send(message)

        try:
            return await super().handle(scope, receive, private_send)
        except StarletteHTTPException as error:
            response = JSONResponse({'detail': error.detail}, status_code=error.status_code,
                                    headers={**(error.headers or {}), **_PRIVATE_HEADERS})
            return await response(scope, receive, private_send)

    def get_route_handler(self):
        original = super().get_route_handler()

        async def handler(request):
            try:
                response = await original(request)
            except (PrototypeRunError, ReviewError) as error:
                return JSONResponse({'detail': {'code': error.code}}, status_code=error.status_code,
                                    headers={'Cache-Control': 'no-store'})
            except RequestValidationError:
                return JSONResponse({'detail': {'code': 'invalid_run_request'}}, status_code=422,
                                    headers={'Cache-Control': 'no-store'})
            except (SQLAlchemyError, OSError):
                return JSONResponse({'detail': {'code': 'run_storage_unavailable'}}, status_code=503,
                                    headers={'Cache-Control': 'no-store'})
            except HTTPException as error:
                error.headers = {**(error.headers or {}), 'Cache-Control': 'no-store'}
                raise
            if 'cache-control' not in response.headers:
                response.headers['Cache-Control'] = 'no-store'
            return response
        return handler


async def _payload(request):
    if request.headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'application/json':
        raise PrototypeRunError(422, 'invalid_run_request')
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > 16384:
            raise PrototypeRunError(422, 'invalid_run_request')

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('duplicate')
            result[key] = value
        return result

    def invalid(value):
        raise ValueError('nonfinite')

    try:
        value = json.loads(data, object_pairs_hook=pairs, parse_constant=invalid)
    except (ValueError, UnicodeError, RecursionError):
        raise PrototypeRunError(422, 'invalid_run_request') from None
    if type(value) is not dict:
        raise PrototypeRunError(422, 'invalid_run_request')
    return value


def create_prototype_run_router(*, controller, require_read, require_control):
    router = APIRouter(prefix='/api/prototype', tags=['prototype file runs'], route_class=_RunRoute)
    # Large scans queue here without occupying the shared worker slots used by Review.
    recording_verification = anyio.CapacityLimiter(1)

    @router.get('/catalog', dependencies=[Depends(require_read)])
    async def catalog():
        return await run_in_threadpool(controller.catalog)

    @router.post('/runs', status_code=202, dependencies=[Depends(require_control)])
    async def start(request: Request):
        return {'run': await run_in_threadpool(controller.start, await _payload(request))}

    @router.get('/runs', dependencies=[Depends(require_read)])
    async def runs(limit: int = Query(default=25, ge=1, le=100), cursor: str | None = None):
        return await run_in_threadpool(controller.list_runs, limit=limit, cursor=cursor)

    @router.get('/runs/{run_id}', dependencies=[Depends(require_read)])
    async def run(run_id: UUID):
        return {'run': await run_in_threadpool(controller.get_run, str(run_id))}

    @router.get('/runs/{run_id}/processing-frame', dependencies=[Depends(require_read)])
    async def processing_frame(run_id: UUID):
        snapshot = await run_in_threadpool(controller.get_processing_frame, str(run_id))
        return JSONResponse(snapshot, headers={
            'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'})

    @router.api_route('/runs/{run_id}/recording', methods=['GET', 'HEAD'], dependencies=[Depends(require_read)])
    async def recording(run_id: UUID, request: Request):
        owned = await anyio.to_thread.run_sync(controller.open_recording, str(run_id), limiter=recording_verification)
        try:
            return RecordingResponse(owned, request)
        except BaseException:
            owned.stream.close()
            raise

    @router.get('/runs/{run_id}/review-summary', dependencies=[Depends(require_read)])
    async def review_summary(run_id: UUID):
        return await run_in_threadpool(controller.get_review_summary, str(run_id))

    @router.get('/runs/{run_id}/tracking-history', dependencies=[Depends(require_read)])
    async def tracking_history(run_id: UUID):
        result = await run_in_threadpool(controller.get_tracking_history, str(run_id))
        return JSONResponse(result, headers=_PRIVATE_HEADERS)

    @router.post('/runs/{run_id}/stop', dependencies=[Depends(require_control)])
    async def stop(run_id: UUID, request: Request):
        if await _payload(request) != {}:
            raise PrototypeRunError(422, 'invalid_run_request')
        return {'run': await run_in_threadpool(controller.stop, str(run_id))}

    @router.get('/runs/{run_id}/tracks', dependencies=[Depends(require_read)])
    async def tracks(run_id: UUID, limit: int = Query(default=25, ge=1, le=100), cursor: str | None = None):
        return await run_in_threadpool(controller.tracks, str(run_id), limit=limit, cursor=cursor)

    @router.get('/runs/{run_id}/tracks/{track_id}/evidence/{evidence_id}.jpg', dependencies=[Depends(require_read)])
    async def image(run_id: UUID, track_id: UUID, evidence_id: str):
        data = await run_in_threadpool(controller.evidence_image, str(run_id), str(track_id), evidence_id)
        return Response(data, media_type='image/jpeg', headers={
            'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'})

    return router
