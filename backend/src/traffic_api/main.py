"""Local application API. Capture and inference are opt-in after API startup."""
import asyncio
import logging
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from traffic_api.analysis import AnalysisSupervisor, CaptureStartBlocked
from traffic_api.camera import CameraSupervisor
from traffic_api.health import check_database, check_relay, relay_available
from traffic_api.settings import PROJECT_ROOT, settings
from traffic_api.database import SessionLocal
from traffic_api.registry import create_registry_router
from traffic_api.passage_api import create_passage_router
from traffic_api.turning_api import create_turning_router
from traffic_api.study_api import create_study_router
from traffic_api.study_speed_api import create_study_speed_router
from traffic_api.tracking import CaptureRegistrationError, TrackPersistence

ALLOWED_ORIGINS = [
    "http://localhost:5173", "http://127.0.0.1:5173",
    "http://localhost:8000", "http://127.0.0.1:8000",
]


def require_local_camera_origin(request: Request) -> None:
    if not request.client or request.client.host not in {"127.0.0.1", "::1"}:
        raise HTTPException(status_code=403, detail="Camera controls are local to this PC")
    origin = request.headers.get("origin")
    if origin is not None and origin not in ALLOWED_ORIGINS:
        raise HTTPException(status_code=403, detail="Origin not allowed for camera controls")


def require_camera_control(request: Request) -> None:
    require_local_camera_origin(request)
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(status_code=415, detail="Camera controls require application/json")


def configure_logging() -> None:
    log_dir = PROJECT_ROOT / "data" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("traffic_api")
    if not any(isinstance(handler, RotatingFileHandler) for handler in logger.handlers):
        handler = RotatingFileHandler(log_dir / "api.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)


def create_app(supervisor=None, database_probe=None, relay_probe=None, analysis_supervisor=None,
               persistence=None, session_factory=SessionLocal, *, enable_remote=False,
               remote_root: Path | None = None, remote_worker_factory=None,
               remote_clock=None, remote_recording_probe=None) -> FastAPI:
    database_probe = database_probe or check_database
    relay_probe = relay_probe or check_relay
    persistence = persistence if persistence is not None else TrackPersistence(settings, session_factory)
    camera = supervisor or CameraSupervisor(
        name=settings.camera_name, width=settings.camera_width,
        height=settings.camera_height, fps=settings.camera_fps,
        ffmpeg_path=settings.ffmpeg_executable,
        publish_url=settings.camera_publish_url,
        log_dir=PROJECT_ROOT / "data" / "logs", relay_available=relay_available,
    )

    def capture_available():
        state = camera.snapshot()
        return bool(state["desired_running"] and state["state"] == "streaming")

    analysis = analysis_supervisor or AnalysisSupervisor(
        python_path=settings.analysis_python, worker_path=settings.analysis_worker,
        weights_path=settings.analysis_weights, source_url=settings.camera_publish_url,
        log_dir=PROJECT_ROOT / "data" / "logs", source_available=capture_available,
        max_fps=settings.analysis_max_fps, cpu_threads=settings.analysis_cpu_threads,
        cpu_core_type=settings.analysis_cpu_core_type,
        opencv_threads=settings.analysis_opencv_threads,
        pipelined_output=settings.analysis_pipelined_output,
        requested_engine=settings.analysis_engine,
        requested_device=settings.analysis_device,
        allow_cpu_fallback=settings.analysis_allow_cpu_fallback,
        tracker=settings.analysis_tracker,
        detection_profile=settings.analysis_detection_profile,
        input_size=settings.analysis_input_size,
        inference_requests=settings.analysis_inference_requests,
        frame_consumer=persistence.submit_frame,
        session_consumer=persistence.end_session,
        session_close_status=persistence.snapshot,
        study_enabled=settings.study_classification_enabled,
        study_bundle=settings.study_classification_bundle,
        assessment_consumer=getattr(persistence,'submit_assessment',None),
        study_context_consumer=getattr(persistence,'register_assessment_context',None),
        speed_calibration=settings.analysis_speed_calibration,
    )
    action_lock = threading.RLock()

    def host_stopped():
        snapshots = (camera.snapshot(), analysis.snapshot())
        return all(not state.get('desired_running') and state.get('state') == 'stopped'
                   and not state.get('pid') for state in snapshots) and not (
            persistence.snapshot().get('capture_start_blocked')
            or snapshots[1].get('capture_start_blocked')
        )

    remote = None
    if enable_remote:
        from traffic_api.remote_capture import RemoteCapture, create_remote_routers
        if remote_worker_factory is None:
            from traffic_api.remote_worker import make_remote_worker_factory
            remote_worker_factory = make_remote_worker_factory(settings)
        options = {}
        if remote_clock is not None:
            options['clock'] = remote_clock
        if remote_recording_probe is not None:
            options['recording_probe'] = remote_recording_probe
        remote = RemoteCapture(
            action_lock=action_lock, host_stopped=host_stopped, sessions=session_factory,
            persistence=persistence, worker_factory=remote_worker_factory,
            root=remote_root if remote_root is not None else PROJECT_ROOT / 'data' / 'remote-recordings',
            **options,
        )

    def pipeline_running():
        return bool((remote is not None and remote.active())
                    or camera.snapshot()['desired_running'] or analysis.snapshot()['desired_running'])

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        configure_logging()
        persistence.open()
        camera.open()
        analysis.open()  # Monitoring only. Neither open() requests capture/inference.
        try:
            if remote is not None:
                remote.open()
            yield
        finally:
            try:
                if remote is not None:
                    await asyncio.to_thread(remote.close)
            finally:
                try:
                    await asyncio.to_thread(study_router.study_package_jobs.close, cancel=True, timeout=10)
                finally:
                    try:
                        await asyncio.to_thread(analysis.close)
                    finally:
                        try:
                            await asyncio.to_thread(camera.close)
                        finally:
                            await asyncio.to_thread(persistence.close)

    application = FastAPI(
        title="Al Ain Traffic Data Collection API", version="0.4.0",
        description="Local camera controls, OpenTrafficCam inference, and health. Start explicitly enables capture and analysis.",
        lifespan=lifespan,
    )
    application.state.camera = camera
    application.state.analysis = analysis
    application.state.persistence = persistence
    if remote is not None:
        application.state.remote_capture = remote
        for router in create_remote_routers(remote, require_local_camera_origin):
            application.include_router(router)

    @application.exception_handler(CaptureStartBlocked)
    async def capture_start_blocked_handler(request, error):
        return JSONResponse(status_code=409, content={'detail': {
            'code': error.code, 'message': str(error)}}, headers={'Cache-Control': 'no-store'})
    application.add_middleware(
        CORSMiddleware, allow_origins=ALLOWED_ORIGINS,
        allow_methods=["GET", "POST", "PUT", "DELETE"] if enable_remote else ["GET", "POST", "PUT"],
        allow_headers=["Content-Type"],
    )
    application.include_router(create_registry_router(
        session_factory=session_factory, require_control=require_camera_control,
        action_lock=action_lock,
        pipeline_running=pipeline_running,
        stream_path=settings.camera_stream_path, persistence_status=persistence.snapshot,
    ))
    application.include_router(create_passage_router(
        session_factory=session_factory, require_control=require_camera_control, action_lock=action_lock,
        pipeline_running=pipeline_running,
    ))

    application.include_router(create_turning_router(
        session_factory=session_factory, require_control=require_camera_control, action_lock=action_lock,
        pipeline_running=pipeline_running,
    ))

    study_router = create_study_router(
        project_root=PROJECT_ROOT, require_control=require_camera_control, session_factory=session_factory,
        allowed_origins=ALLOWED_ORIGINS,
    )
    application.include_router(study_router)
    application.state.study_package_jobs = study_router.study_package_jobs
    application.include_router(create_study_speed_router(
        project_root=PROJECT_ROOT, require_control=require_camera_control,
    ))
    from traffic_api.live_speed import create_live_speed_router
    application.include_router(create_live_speed_router(session_factory))

    def require_capture_admission():
        if remote is not None and remote.active():
            raise HTTPException(status_code=409, detail={
                'code': 'capture_busy', 'message': 'A guest capture is active or still closing'})
        if (persistence.snapshot().get('capture_start_blocked')
                or analysis.snapshot().get('capture_start_blocked')):
            raise HTTPException(status_code=409, detail={
                'code': 'prior_session_close_pending',
                'message': 'Previous analysis session is still being journaled'})

    def prepare_saved_capture():
        require_capture_admission()
        try:
            camera_id=persistence.prepare_capture()
            if hasattr(analysis,'bind_speed_camera'):
                analysis.bind_speed_camera(str(camera_id))
            if settings.study_classification_enabled:
                analysis.bind_study_camera(str(camera_id))
        except CaptureRegistrationError as error:
            detail = {'code': error.code, 'message': str(error)} if error.code else str(error)
            raise HTTPException(status_code=error.status_code, detail=detail) from None

    @application.get("/health", tags=["operations"])
    def health() -> dict:
        return {"status": "ok"}

    @application.get("/health/database", tags=["operations"])
    def database_health() -> dict:
        result = database_probe()
        if result["status"] != "ok":
            raise HTTPException(status_code=503, detail="Database unavailable")
        return {"status": "ok"}

    @application.get("/api/system/status", tags=["operations"])
    def system_status(response: Response) -> dict:
        response.headers["Cache-Control"] = "no-store"
        relay = relay_probe()
        snapshot = camera.snapshot()
        return {
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "api": {"status": "ok", "detail": "API available"},
            "database": database_probe(),
            "relay": {"status": relay["status"], "detail": relay["detail"]},
            "camera": snapshot, "analysis": analysis.snapshot(),
            "persistence": persistence.snapshot(),
            "remote_capture_active": remote is not None and remote.active(),
            "stream": {"hls_url": settings.camera_hls_url,
                       "ready": bool(snapshot["desired_running"] and relay.get("stream_ready", False))},
        }

    @application.get("/api/analysis/latest", tags=["analysis"])
    def latest_analysis(
        response: Response,
        after_session: str | None = Query(default=None, min_length=1, max_length=64),
        after_frame_id: int | None = Query(default=None, ge=0, le=2**63 - 1),
    ) -> dict:
        response.headers["Cache-Control"] = "no-store"
        if (after_session is None) != (after_frame_id is None):
            raise HTTPException(
                status_code=422,
                detail="after_session and after_frame_id must be provided together",
            )
        return analysis.latest(after_session=after_session, after_frame_id=after_frame_id)

    @application.post("/api/analysis/restart", dependencies=[Depends(require_camera_control)], tags=["analysis"])
    def restart_analysis(response: Response) -> dict:
        response.headers["Cache-Control"] = "no-store"
        with action_lock:
            require_capture_admission()
            camera_state = camera.snapshot()
            if not (camera_state.get("desired_running") and camera_state.get("state") == "streaming"):
                raise HTTPException(status_code=409, detail="Camera must be streaming to restart analysis")
            analysis.stop()
            prepare_saved_capture()
            result = analysis.restart()
        logging.getLogger(__name__).info("Analysis-only restart state=%s", result.get("state"))
        return result

    def camera_action(action: str, response: Response) -> dict:
        response.headers["Cache-Control"] = "no-store"
        with action_lock:
            if action == "stop":
                try:
                    analysis.stop()
                finally:
                    result = camera.stop()
            elif action == "restart":
                require_capture_admission()
                try:
                    analysis.stop()
                except Exception:
                    camera.stop()
                    raise
                prepare_saved_capture()
                result = camera.restart()
                analysis.start()
            else:
                require_capture_admission()
                if not (camera.snapshot()['desired_running'] or analysis.snapshot()['desired_running']):
                    prepare_saved_capture()
                result = camera.start()
                analysis.start()
        logging.getLogger(__name__).info("Camera action=%s state=%s", action, result["state"])
        return result

    @application.post("/api/camera/start", dependencies=[Depends(require_camera_control)], tags=["camera"])
    def start_camera(response: Response) -> dict:
        return camera_action("start", response)

    @application.post("/api/camera/stop", dependencies=[Depends(require_camera_control)], tags=["camera"])
    def stop_camera(response: Response) -> dict:
        return camera_action("stop", response)

    @application.post("/api/camera/restart", dependencies=[Depends(require_camera_control)], tags=["camera"])
    def restart_camera(response: Response) -> dict:
        return camera_action("restart", response)

    return application


app = create_app()
