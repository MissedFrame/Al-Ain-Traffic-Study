"""Explicit private prototype assembly. No global app, camera or original .env."""
from __future__ import annotations

from contextlib import asynccontextmanager
from contextvars import ContextVar
import asyncio
from pathlib import Path
import re

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from traffic_api.operator_review_api import create_operator_review_router
from traffic_api.operator_reviews import ReviewError, ReviewScope
from traffic_api.prototype_run_api import create_prototype_run_router
from traffic_api.prototype_run_controller import PrototypeRunController, PrototypeRunError
from traffic_api.study_api import create_study_router


def create_prototype_app(*, controller, session_factory, project_root: Path,
                         frontend_dist: Path, origin='http://127.0.0.1:18086',
                         live_controller=None, review_scope_resolver=None,
                         prototype_run_resolver=None, recording_pilot_runner=None, recording_shadow=None):
    """All mutable/runtime dependencies are supplied by trusted private setup."""
    if origin != 'http://127.0.0.1:18086':
        raise ValueError('Prototype requires its declared same-origin API')
    project = Path(project_root).resolve()
    build = Path(frontend_dist).resolve()
    if not project.is_relative_to(controller.private_root) or not build.is_relative_to(controller.private_root):
        raise ValueError('Prototype project/build must be private')
    if not (build / 'index.html').is_file():
        raise ValueError('Compile the private frontend before serving the prototype')
    request_scope = ContextVar('prototype_review_scope', default=None)

    def check_local(request: Request):
        if not request.client or request.client.host not in ('127.0.0.1', '::1'):
            raise PrototypeRunError(403, 'prototype_loopback_required')
        if getattr(controller, 'recording_imports', None) is not None and request.headers.getlist('host') != ['127.0.0.1:18086']:
            raise PrototypeRunError(403, 'prototype_origin_mismatch')
        if request.headers.get('origin') not in (None, origin):
            raise PrototypeRunError(403, 'prototype_origin_mismatch')

    async def require_read(request: Request):
        check_local(request)

    async def require_control(request: Request):
        check_local(request)
        if request.headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'application/json':
            raise PrototypeRunError(422, 'invalid_prototype_request')

    def scope_provider():
        scope = request_scope.get()
        if scope is None:
            raise ReviewError(422, 'prototype_run_scope_required')
        return scope

    def selected_owner(run_id):
        # Positive file discovery comes first. Only absence admits a lookup in
        # the separately owned live namespace; integrity failures never fall
        # through to another source with a coincidentally matching identity.
        try:
            controller.get_run(run_id)
        except PrototypeRunError as error:
            if error.status_code != 404:
                raise
            if live_controller is not None and live_controller.owns_segment(run_id):
                return live_controller
            raise
        return controller

    def resolve_scope(run_id):
        owner = selected_owner(run_id)
        if owner is controller:
            return controller.review_scope(run_id)
        return owner.review_scope_closed(run_id)

    def resolve_report(run_id, manifest_sha256):
        owner = selected_owner(run_id)
        if owner is controller:
            return controller.resolve_run(run_id, manifest_sha256)
        return owner.resolve_closed_segment(run_id, manifest_sha256)

    # Preserve the old file-only default without extra lookups or live imports.
    scope_resolver = review_scope_resolver or (resolve_scope if live_controller is not None else controller.review_scope)
    report_resolver = prototype_run_resolver or (resolve_report if live_controller is not None else controller.resolve_run)

    study_router = create_study_router(project_root=project, require_control=require_control,
        session_factory=session_factory, allowed_origins=[origin], prototype_only=True,
        prototype_run_resolver=report_resolver)
    recording_report_jobs = None
    recording_review = None
    shadow_jobs = None
    if getattr(controller, 'recording_imports', None) is not None:
        from traffic_api.recording_report_api import RecordingReportJobs, create_recording_report_router
        from traffic_api.recording_review import RecordingReview, create_recording_review_router
        recording_report_jobs = RecordingReportJobs(project_root=project, controller=controller,
                                                    session_factory=session_factory)
        if recording_shadow is not None:
            from traffic_api.recording_shadow_api import RecordingShadowJobs
            shadow_jobs = RecordingShadowJobs(reports=recording_report_jobs, **recording_shadow)
        recording_review = RecordingReview(controller=controller, session_factory=session_factory, project_root=project)
        if isinstance(controller, PrototypeRunController):
            def complete_recording(run_id, cancelled, playback_ready):
                def prepare_review(selected_id):
                    recording_review.prepare(selected_id, cancelled=cancelled)
                    playback_ready()

                return recording_report_jobs.prepare_recording(run_id, cancelled=cancelled,
                    prepare_review=prepare_review, pilot_runner=recording_pilot_runner)

            controller.configure_recording_completion(complete_recording)

    @asynccontextmanager
    async def lifespan(application):
        try:
            if recording_review is not None and isinstance(controller, PrototypeRunController):
                await run_in_threadpool(controller.resume_recording_completion)
            yield
        finally:
            if shadow_jobs is not None:
                await run_in_threadpool(shadow_jobs.close)
            report_close = None
            if recording_report_jobs is not None:
                report_close = asyncio.create_task(run_in_threadpool(recording_report_jobs.close))
            if live_controller is None:
                application.state.controller_shutdown = await run_in_threadpool(controller.close, timeout=30)
            else:
                # Start both cancellation paths immediately; a slow file drain
                # must not postpone live Stop or lease/child cleanup.
                file_result, live_result = await asyncio.gather(
                    run_in_threadpool(controller.close, timeout=30),
                    run_in_threadpool(live_controller.close, timeout=30), return_exceptions=True)
                if not isinstance(file_result, dict):
                    file_result = {'completed': False, 'error_code': 'file_shutdown_failed'}
                if not isinstance(live_result, dict):
                    live_result = {'completed': False, 'child_exited': False, 'drain_state': 'unknown'}
                file_complete = file_result.get('completed') is True and all(
                    run.get('drain_state') == 'drained' and run.get('journal_pending') == 0
                    for run in file_result.get('runs', []))
                live_complete = (live_result.get('completed') is True and
                    live_result.get('child_exited') is True and live_result.get('drain_state') == 'drained')
                application.state.controller_shutdown = {'completed': file_complete and live_complete,
                    'file': file_result, 'live': live_result}
            application.state.package_shutdown = await run_in_threadpool(
                study_router.study_package_jobs.close, cancel=True, timeout=10)
            if report_close is not None:
                application.state.recording_report_shutdown = await report_close

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.controller = controller
    app.state.live_controller = live_controller
    app.state.study_router = study_router
    app.state.recording_report_jobs = recording_report_jobs

    @app.middleware('http')
    async def private_boundary(request: Request, call_next):
        token = None
        try:
            check_local(request)
            path = request.url.path
            if re.fullmatch(r'/api/prototype/tracks/[^/]+/reviews', path):
                values = request.query_params.getlist('run_id')
                if len(values) != 1:
                    raise PrototypeRunError(422, 'prototype_run_scope_required')
                # Resolve before disclosure, then set context in this request's
                # async task. AnyIO carries it into the primitive's worker thread.
                scope = await run_in_threadpool(scope_resolver, values[0])
                if not isinstance(scope, ReviewScope) or len(scope.camera_ids) != 1 or len(scope.session_ids) != 1:
                    raise ReviewError(422, 'prototype_run_scope_required')
                token = request_scope.set(scope)
            response = await call_next(request)
            if 'cache-control' not in response.headers:
                response.headers['Cache-Control'] = 'no-store'
            return response
        except (PrototypeRunError, ReviewError) as error:
            return JSONResponse({'detail': {'code': error.code}}, status_code=error.status_code,
                                headers={'Cache-Control': 'no-store'})
        finally:
            if token is not None:
                request_scope.reset(token)

    @app.exception_handler(PrototypeRunError)
    async def run_error(request, error):
        return JSONResponse({'detail': {'code': error.code}}, status_code=error.status_code,
                            headers={'Cache-Control': 'no-store'})

    app.include_router(create_prototype_run_router(controller=controller,
        require_read=require_read, require_control=require_control))
    if getattr(controller, 'recording_imports', None) is not None and getattr(controller, 'only_recording', None) is None:
        from traffic_api.recording_import import create_recording_import_router
        app.include_router(create_recording_import_router(
            controller.recording_imports, require_read, input_view=controller.import_view))
    if recording_report_jobs is not None:
        app.include_router(create_recording_report_router(jobs=recording_report_jobs,
            require_read=require_read, require_control=require_control))
        app.include_router(create_recording_review_router(controller=controller, session_factory=session_factory,
            project_root=project, require_read=require_read, review=recording_review))
    if shadow_jobs is not None:
        from traffic_api.recording_shadow_api import create_recording_shadow_router
        app.include_router(create_recording_shadow_router(shadow_jobs, require_read, require_control))
    if live_controller is not None:
        from traffic_api.live_run_api import create_live_run_router, create_live_segment_router
        app.include_router(create_live_run_router(controller=live_controller,
            require_read=require_read, require_control=require_control))
        app.include_router(create_live_segment_router(controller=live_controller, require_read=require_read))
    app.include_router(create_operator_review_router(session_factory=session_factory,
        require_read=require_read, require_control=require_control, scope_provider=scope_provider))
    app.include_router(study_router)

    @app.get('/')
    async def root():
        return RedirectResponse('/prototype', status_code=303)

    @app.get('/prototype')
    @app.get('/prototype/')
    async def prototype():
        return FileResponse(build / 'index.html')

    @app.get('/{asset:path}')
    async def asset_file(asset: str):
        if asset.startswith(('api/', '__')):
            raise HTTPException(404, 'Not found')
        path = (build / asset).resolve()
        if not path.is_relative_to(build) or not path.is_file():
            raise HTTPException(404, 'Not found')
        return FileResponse(path)

    return app
