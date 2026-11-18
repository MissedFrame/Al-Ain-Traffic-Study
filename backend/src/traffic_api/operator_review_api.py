"""Injectable task-private operator routes; no application/capture lifecycle."""
from __future__ import annotations

import json
from typing import Callable
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from traffic_api.operator_reviews import (ReviewError, ReviewScope, assign_review,
    get_review_history)


class _ReviewRoute(APIRoute):
    async def handle(self, scope, receive, send):
        # Method rejection happens before get_route_handler/dependencies. Stamp
        # that response too, without admitting HEAD or invoking the endpoint.
        async def no_store_send(message):
            if message['type'] == 'http.response.start':
                message = dict(message)
                message['headers'] = [(key, value) for key, value in message.get('headers', [])
                    if key.lower() != b'cache-control'] + [(b'cache-control', b'no-store')]
            await send(message)

        try:
            await super().handle(scope, receive, no_store_send)
        except StarletteHTTPException as error:
            error.headers = {**(error.headers or {}), 'Cache-Control': 'no-store'}
            if error.status_code != 405:
                raise
            response = JSONResponse(status_code=405, content={'detail': error.detail}, headers=error.headers)
            await response(scope, receive, no_store_send)

    def get_route_handler(self):
        original = super().get_route_handler()

        async def handler(request):
            try:
                response = await original(request)
            except ReviewError as error:
                return JSONResponse(status_code=error.status_code, content={'detail': {'code': error.code}},
                    headers={'Cache-Control': 'no-store'})
            except RequestValidationError:
                return JSONResponse(status_code=422, content={'detail': {'code': 'invalid_review_request'}},
                    headers={'Cache-Control': 'no-store'})
            except HTTPException as error:
                error.headers = {**(error.headers or {}), 'Cache-Control': 'no-store'}
                raise
            response.headers['Cache-Control'] = 'no-store'
            return response
        return handler


async def _payload(request: Request):
    # All valid bounded fields fit comfortably without unbounded body buffering.
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > 16384:
            raise ReviewError(422, 'invalid_review_request')
        data.extend(chunk)
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('Duplicate JSON field')
            result[key] = value
        return result

    def invalid_constant(value):
        raise ValueError('Nonfinite JSON')

    try: return json.loads(data, object_pairs_hook=pairs, parse_constant=invalid_constant)
    except (ValueError, UnicodeError, RecursionError):
        raise ReviewError(422, 'invalid_review_request') from None


def create_operator_review_router(*, session_factory, require_read, require_control,
                                  scope_provider: Callable[[], ReviewScope]) -> APIRouter:
    """Mount only guarded review routes using explicit trusted task scope."""
    router = APIRouter(prefix='/api/prototype/tracks', tags=['prototype operator review'],
        route_class=_ReviewRoute)

    def execute(track_id, *, payload=None, limit=25, before_revision=None, write=False):
        try:
            scope = scope_provider()
            with session_factory() as session:
                try:
                    if write:
                        result = assign_review(session, track_id, payload, scope)
                        session.commit()
                    else:
                        result = get_review_history(session, track_id, scope,
                            limit=limit, before_revision=before_revision)
                        session.rollback()  # Release the read lock without changing state.
                    return result
                except Exception:
                    session.rollback()
                    raise
        except ReviewError:
            raise
        except (SQLAlchemyError, OSError):
            raise ReviewError(503, 'review_storage_unavailable') from None

    @router.get('/{track_id}/reviews', dependencies=[Depends(require_read)])
    async def history(track_id: UUID, limit: int = Query(default=25, ge=1, le=100),
                      before_revision: int | None = Query(default=None, ge=1, le=2**63-1)):
        return await run_in_threadpool(execute, track_id, limit=limit, before_revision=before_revision)

    @router.post('/{track_id}/reviews', dependencies=[Depends(require_control)])
    async def assign(track_id: UUID, request: Request):
        if request.headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'application/json':
            raise ReviewError(422, 'invalid_review_request')
        payload = await _payload(request)
        return await run_in_threadpool(execute, track_id, payload=payload, write=True)

    return router
