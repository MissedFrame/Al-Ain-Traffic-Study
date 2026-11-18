"""Bounded private live routes. Trusted injected controller owns all work."""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException

from traffic_api.live_frame_protocol import LiveProtocolError
from traffic_api.live_run_controller import LiveRunError
from traffic_api.prototype_run_controller import PrototypeRunError


_HEADERS = {'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'}


class _LiveRoute(APIRoute):
    async def handle(self, scope, receive, send):
        async def private_send(message):
            if message['type'] == 'http.response.start':
                headers = [(key, value) for key, value in message.get('headers', [])
                    if key.lower() not in (b'cache-control', b'x-content-type-options')]
                headers.extend((key.lower().encode('ascii'), value.encode('ascii'))
                    for key, value in _HEADERS.items())
                message = {**message, 'headers': headers}
            await send(message)
        try:
            return await super().handle(scope, receive, private_send)
        except HTTPException as error:
            response = JSONResponse({'detail': {'code': 'invalid_live_request'}},
                status_code=error.status_code, headers={**(error.headers or {}), **_HEADERS})
            return await response(scope, receive, private_send)

    def get_route_handler(self):
        original = super().get_route_handler()
        async def handler(request):
            try:
                return await original(request)
            except PrototypeRunError as error:
                return JSONResponse({'detail': {'code': error.code}}, status_code=error.status_code, headers=_HEADERS)
            except RequestValidationError:
                return JSONResponse({'detail': {'code': 'invalid_live_request'}}, status_code=422, headers=_HEADERS)
            except LiveProtocolError:
                return JSONResponse({'detail': {'code': 'live_worker_unavailable'}}, status_code=503, headers=_HEADERS)
            except (SQLAlchemyError, OSError):
                return JSONResponse({'detail': {'code': 'live_persistence_unavailable'}}, status_code=503, headers=_HEADERS)
        return handler


async def _payload(request, *, frame=False):
    if request.headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'application/json':
        raise LiveRunError(422, 'invalid_live_request')
    maximum = 2 * 1024 * 1024 if frame else 16 * 1024
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > maximum:
            raise LiveRunError(413 if frame else 422,
                               'live_frame_too_large' if frame else 'invalid_live_request')
        body.extend(chunk)
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('duplicate')
            result[key] = value
        return result
    def invalid(_):
        raise ValueError('nonfinite')
    try:
        value = json.loads(body, object_pairs_hook=pairs, parse_constant=invalid)
        # Exponent overflow can produce infinity without invoking parse_constant.
        from traffic_api.live_frame_protocol import canonical_json
        canonical_json(value)
    except (ValueError, TypeError, UnicodeError, RecursionError, OverflowError):
        raise LiveRunError(422, 'invalid_live_request') from None
    if type(value) is not dict:
        raise LiveRunError(422, 'invalid_live_request')
    return value


def _query(request, allowed):
    if any(key not in allowed or len(request.query_params.getlist(key)) != 1
           for key in request.query_params):
        raise LiveRunError(422, 'invalid_live_request')


def create_live_run_router(*, controller, require_read, require_control):
    router = APIRouter(prefix='/api/prototype/live-runs', tags=['private live capture'], route_class=_LiveRoute)

    @router.post('', status_code=202, dependencies=[Depends(require_control)])
    async def start(request: Request):
        return {'run': await run_in_threadpool(controller.start, await _payload(request))}

    @router.get('/{run_id}', dependencies=[Depends(require_read)])
    async def get(run_id: str):
        return {'run': await run_in_threadpool(controller.get, run_id)}

    @router.post('/{run_id}/frames', dependencies=[Depends(require_control)])
    async def frame(run_id: str, request: Request):
        return await run_in_threadpool(controller.submit_frame, run_id, await _payload(request, frame=True))

    @router.post('/{run_id}/geometry', dependencies=[Depends(require_control)])
    async def geometry(run_id: str, request: Request):
        return await run_in_threadpool(controller.save_geometry, run_id, await _payload(request))

    @router.post('/{run_id}/lease', dependencies=[Depends(require_control)])
    async def lease(run_id: str, request: Request):
        return {'run': await run_in_threadpool(controller.renew_lease, run_id, await _payload(request))}

    @router.post('/{run_id}/stop', status_code=202, dependencies=[Depends(require_control)])
    async def stop(run_id: str, request: Request):
        return {'run': await run_in_threadpool(controller.stop, run_id, await _payload(request))}

    return router


def create_live_segment_router(*, controller, require_read):
    router = APIRouter(prefix='/api/prototype/live-segments', tags=['closed live segments'], route_class=_LiveRoute)

    @router.get('', dependencies=[Depends(require_read)])
    async def segments(request: Request, limit: int = Query(default=25, ge=1, le=100), cursor: str | None = None):
        _query(request, {'limit', 'cursor'})
        return await run_in_threadpool(controller.list_closed_segments, limit=limit, cursor=cursor)

    @router.get('/{segment_run_id}', dependencies=[Depends(require_read)])
    async def segment(segment_run_id: str):
        return await run_in_threadpool(controller.get_closed_segment, segment_run_id)

    @router.get('/{segment_run_id}/tracks', dependencies=[Depends(require_read)])
    async def tracks(segment_run_id: str, request: Request, limit: int = Query(default=25, ge=1, le=100), cursor: str | None = None):
        _query(request, {'limit', 'cursor'})
        return await run_in_threadpool(controller.closed_tracks, segment_run_id, limit=limit, cursor=cursor)

    @router.get('/{segment_run_id}/review-summary', dependencies=[Depends(require_read)])
    async def summary(segment_run_id: str):
        return await run_in_threadpool(controller.get_closed_summary, segment_run_id)

    @router.get('/{segment_run_id}/tracks/{track_id}/evidence/{evidence_id}.jpg', dependencies=[Depends(require_read)])
    async def evidence(segment_run_id: str, track_id: str, evidence_id: str):
        image = await run_in_threadpool(controller.closed_evidence, segment_run_id, track_id, evidence_id)
        return Response(content=image, media_type='image/jpeg', headers=_HEADERS)

    return router
