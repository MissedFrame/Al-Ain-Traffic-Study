"""Local registry API for sites, cameras, active source selection, and saved tracks."""

from __future__ import annotations

import base64
import binascii
from collections.abc import Callable, Generator, Mapping
from datetime import datetime, timezone
import json
import logging
import math
import time
import re
from threading import RLock
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import desc, func, select, tuple_, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from traffic_api.models import Camera, Site, VehicleTrack


LOGGER = logging.getLogger(__name__)
TRACK_LABELS = ("person", "bicycle", "car", "motorcycle", "bus", "truck")
_MEDIA_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_MAX_PAGE_SIZE = 100


class SiteCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    name: str = Field(min_length=1, max_length=160)
    timezone_name: str = Field(default="Asia/Dubai", min_length=1, max_length=64)

    @field_validator("timezone_name")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError("timezone_name must be a valid IANA time zone") from exc
        return value


class CameraCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    site_id: UUID
    name: str = Field(min_length=1, max_length=120)
    media_path: str = Field(min_length=1, max_length=160)

    @field_validator("media_path")
    @classmethod
    def validate_media_path(cls, value: str) -> str:
        # Media paths are metadata and are never opened by this API. Keep them
        # path-safe nonetheless; only the configured exact path can be started.
        parts = value.split("/")
        if (value.startswith("/") or value.endswith("/")
                or any(part in {"", ".", ".."} or not _MEDIA_SEGMENT.fullmatch(part) for part in parts)):
            raise ValueError("media_path must contain safe path segments")
        return value


class EmptyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _site_dict(site: Site) -> dict[str, Any]:
    return {"id": str(site.id), "name": site.name, "timezone_name": site.timezone_name}


def _camera_dict(camera: Camera, site_name: str, *, can_activate: bool = False) -> dict[str, Any]:
    return {
        "id": str(camera.id),
        "site_id": str(camera.site_id),
        "site_name": site_name,
        "name": camera.name,
        "media_path": camera.media_path,
        "is_enabled": bool(camera.is_enabled),
        "is_active": bool(camera.is_active),
        "can_activate": bool(can_activate),
    }


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _encode_cursor(track: VehicleTrack) -> str:
    payload = json.dumps({
        "started_at": _utc(track.started_at).isoformat(),
        "id": str(track.id),
    }, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_cursor(value: str) -> tuple[datetime, UUID]:
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
        data = json.loads(raw.decode("utf-8"))
        started_at = datetime.fromisoformat(data["started_at"])
        if started_at.tzinfo is None:
            raise ValueError("timestamp has no time zone")
        return started_at.astimezone(timezone.utc), UUID(data["id"])
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError, KeyError,
            TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="Invalid track cursor") from exc


def _pipeline_active(pipeline_running: Callable[[], bool]) -> bool:
    try:
        return bool(pipeline_running())
    except Exception as exc:
        LOGGER.warning("Could not determine camera pipeline state (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Pipeline state unavailable") from exc


def _persistence_snapshot(callback: Callable[[], Mapping[str, Any]] | None) -> dict[str, Any]:
    if callback is None:
        return {"status": "ok", "pending": 0, "error": None,
                "dropped_count": 0, "last_success_at": None,
                "outbox_pending_bytes": 0, "outbox_disk_bytes": 0,
                "oldest_pending_age_seconds": None}
    try:
        state = callback()
    except Exception as exc:
        LOGGER.warning("Could not read persistence status (%s)", type(exc).__name__)
        return {"status": "error", "pending": 0, "error": "Persistence status unavailable",
                "dropped_count": 0, "last_success_at": None,
                "outbox_pending_bytes": 0, "outbox_disk_bytes": 0,
                "oldest_pending_age_seconds": None}
    if not isinstance(state, Mapping):
        return {"status": "error", "pending": 0, "error": "Persistence status unavailable",
                "dropped_count": 0, "last_success_at": None,
                "outbox_pending_bytes": 0, "outbox_disk_bytes": 0,
                "oldest_pending_age_seconds": None}
    status = state.get("status", "error")
    if status not in {"ok", "pending", "error"}:
        status = "error"
    pending = state.get("pending", 0)
    try:
        pending = max(0, int(pending)) if not isinstance(pending, bool) else 0
    except (TypeError, ValueError):
        pending = 0
    dropped_count = state.get("dropped_count", 0)
    try:
        dropped_count = max(0, int(dropped_count)) if not isinstance(dropped_count, bool) else 0
    except (TypeError, ValueError):
        dropped_count = 0
    last_success_at = state.get("last_success_at")
    if isinstance(last_success_at, str):
        try:
            parsed_success_at = datetime.fromisoformat(last_success_at.replace("Z", "+00:00"))
            if parsed_success_at.tzinfo is None:
                last_success_at = None
            else:
                last_success_at = parsed_success_at.astimezone(timezone.utc).isoformat()
        except ValueError:
            last_success_at = None
    else:
        last_success_at = None
    outbox_pending_bytes = _nonnegative_int(state.get("outbox_pending_bytes"))
    outbox_disk_bytes = _nonnegative_int(state.get("outbox_disk_bytes"))
    oldest_age = state.get("oldest_pending_age_seconds")
    try:
        oldest_age_float = float(oldest_age)
    except (TypeError, ValueError, OverflowError):
        oldest_age_float = math.nan
    if (isinstance(oldest_age, bool) or not math.isfinite(oldest_age_float)
            or oldest_age_float < 0):
        oldest_age = None
    else:
        oldest_age = round(oldest_age_float, 3)
    # Do not reflect arbitrary callback strings (which could contain a URL,
    # path, or driver details). The sticky dropped_count preserves evidence of
    # rejected events even after a later retry clears the transient error.
    error = "Persistence reported an error; see local logs" if status == "error" else None
    return {"status": status, "pending": pending, "error": error,
            "dropped_count": dropped_count, "last_success_at": last_success_at,
            "outbox_pending_bytes": outbox_pending_bytes,
            "outbox_disk_bytes": outbox_disk_bytes,
            "oldest_pending_age_seconds": oldest_age,
            "outbox_warning": state.get("outbox_warning") is True,
            "disk_warning": state.get("disk_warning") is True,
            **{name: _nonnegative_int(state[name]) if type(state.get(name)) is int else None
               for name in ("outbox_payload_limit", "outbox_row_limit", "outbox_seconds_remaining",
                            "disk_free_bytes", "accepted_since_start", "journaled_since_start",
                            "committed_since_start", "ingress_pending", "journal_pending")}}


def _nonnegative_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def create_registry_router(
    *,
    session_factory: sessionmaker,
    require_control: Callable[..., Any],
    action_lock: RLock,
    pipeline_running: Callable[[], bool],
    stream_path: str,
    persistence_status: Callable[[], Mapping[str, Any]] | None = None,
) -> APIRouter:
    """Build registry routes with app-owned controls and database dependencies.

    The router does not import ``main``. The API app injects its existing JSON
    control guard and lifecycle lock so camera selection cannot race Start.
    """
    router = APIRouter(prefix="/api")
    # Only aggregate history is cached. Camera readiness and queue pressure
    # must remain fresh, even if a second viewer polls within this window.
    counts_lock = RLock()
    counts_until = 0.0
    counts = ()

    def history_totals(session):
        nonlocal counts, counts_until
        with counts_lock:
            if time.monotonic() >= counts_until:
                counts = session.execute(
                    select(VehicleTrack.observed_label, func.count(VehicleTrack.id))
                    .group_by(VehicleTrack.observed_label)
                ).all()
                counts_until = time.monotonic() + 5
            return counts

    def db_session() -> Generator[Session, None, None]:
        with session_factory() as session:
            yield session

    def registry_unavailable(exc: Exception) -> HTTPException:
        LOGGER.warning("Registry database operation failed (%s)", type(exc).__name__)
        return HTTPException(status_code=503, detail="Registry unavailable")

    def camera_eligible(camera: Camera, running: bool) -> bool:
        return bool(camera.is_enabled and camera.media_path == stream_path and not running)

    def get_camera_payload(session: Session, camera: Camera, running: bool) -> dict[str, Any]:
        site_name = session.scalar(select(Site.name).where(Site.id == camera.site_id))
        return _camera_dict(camera, site_name or "", can_activate=camera_eligible(camera, running))

    @router.get("/sites", tags=["registry"])
    def list_sites(response: Response, session: Session = Depends(db_session)) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        try:
            sites = session.scalars(select(Site).order_by(Site.name, Site.id)).all()
            return {"items": [_site_dict(site) for site in sites]}
        except SQLAlchemyError as exc:
            raise registry_unavailable(exc)

    @router.post("/sites", status_code=201, dependencies=[Depends(require_control)], tags=["registry"])
    def create_site(payload: SiteCreate, response: Response, session: Session = Depends(db_session)) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        try:
            site = Site(name=payload.name, timezone_name=payload.timezone_name)
            session.add(site)
            session.commit()
            session.refresh(site)
            return {"site": _site_dict(site)}
        except IntegrityError as exc:
            session.rollback()
            raise HTTPException(status_code=409, detail="A site with this name already exists") from exc
        except SQLAlchemyError as exc:
            session.rollback()
            raise registry_unavailable(exc)

    @router.get("/cameras", tags=["registry"])
    def list_cameras(response: Response, session: Session = Depends(db_session)) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        running = _pipeline_active(pipeline_running)
        try:
            rows = session.execute(
                select(Camera, Site.name).join(Site, Site.id == Camera.site_id)
                .order_by(Site.name, Camera.name, Camera.id)
            ).all()
            active = next((camera for camera, _ in rows if camera.is_active), None)
            return {
                "items": [_camera_dict(camera, site_name,
                                       can_activate=camera_eligible(camera, running))
                          for camera, site_name in rows],
                "active_camera_id": str(active.id) if active is not None else None,
            }
        except SQLAlchemyError as exc:
            raise registry_unavailable(exc)

    @router.post("/cameras", status_code=201, dependencies=[Depends(require_control)], tags=["registry"])
    def create_camera(payload: CameraCreate, response: Response, session: Session = Depends(db_session)) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        # Read lifecycle state before committing so a state-check failure can
        # never turn a successful metadata write into an apparent API failure.
        running = _pipeline_active(pipeline_running)
        try:
            site = session.get(Site, payload.site_id)
            if site is None:
                raise HTTPException(status_code=404, detail="Site not found")
            camera = Camera(site_id=site.id, name=payload.name, media_path=payload.media_path)
            session.add(camera)
            session.commit()
            session.refresh(camera)
            return {"camera": _camera_dict(camera, site.name,
                                           can_activate=camera_eligible(camera, running))}
        except HTTPException:
            session.rollback()
            raise
        except IntegrityError as exc:
            session.rollback()
            raise HTTPException(status_code=409, detail="Camera name or media path already exists") from exc
        except SQLAlchemyError as exc:
            session.rollback()
            raise registry_unavailable(exc)

    @router.get("/registry/status", tags=["registry"])
    def registry_status(response: Response, session: Session = Depends(db_session)) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        running = _pipeline_active(pipeline_running)
        try:
            rows = session.execute(
                select(Camera, Site.name).join(Site, Site.id == Camera.site_id)
                .where(Camera.is_active.is_(True))
            ).all()
            # The partial unique index protects the invariant. Fail closed if a
            # legacy or manually modified database nevertheless has >1 active.
            if len(rows) > 1:
                LOGGER.error("Registry contains multiple active cameras")
                raise HTTPException(status_code=503, detail="Active camera state is invalid")
            active_camera = rows[0][0] if rows else None
            site_name = rows[0][1] if rows else ""
            counts = history_totals(session)
            saved_by_label = {label: 0 for label in TRACK_LABELS}
            saved_tracks = 0
            for label, count_value in counts:
                saved_tracks += int(count_value)
                if label is not None:
                    saved_by_label[str(label)] = int(count_value)
            persistence = _persistence_snapshot(persistence_status)
            persistence.update({"saved_tracks": saved_tracks, "saved_by_label": saved_by_label})
            is_eligible = bool(active_camera and camera_eligible(active_camera, running))
            if not active_camera:
                reason = "no_active_camera"
            elif not active_camera.is_enabled:
                reason = "camera_disabled"
            elif active_camera.media_path != stream_path:
                reason = "unsupported_media_path"
            elif running:
                reason = "pipeline_running"
            else:
                reason = None
            return {
                "active_camera_id": str(active_camera.id) if active_camera else None,
                "active_camera": (_camera_dict(active_camera, site_name, can_activate=is_eligible)
                                  if active_camera else None),
                "can_activate": is_eligible,
                "reason": reason,
                "pipeline_running": running,
                "persistence": persistence,
            }
        except HTTPException:
            raise
        except SQLAlchemyError as exc:
            raise registry_unavailable(exc)

    @router.post("/cameras/{camera_id}/activate", dependencies=[Depends(require_control)], tags=["registry"])
    def activate_camera(camera_id: UUID, payload: EmptyRequest, response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        # Root camera Start/Stop uses this same lock. Holding it while checking
        # state and committing prevents Start racing an active-camera switch.
        with action_lock:
            if _pipeline_active(pipeline_running):
                raise HTTPException(status_code=409, detail="Stop capture and analysis before changing the active camera")
            try:
                with session_factory() as session:
                    camera = session.get(Camera, camera_id)
                    if camera is None:
                        raise HTTPException(status_code=404, detail="Camera not found")
                    if not camera.is_enabled:
                        raise HTTPException(status_code=409, detail="Camera is disabled")
                    if camera.media_path != stream_path:
                        raise HTTPException(status_code=409, detail="Camera media path is not supported by this capture device")
                    # Clear first, then set the selected row in one transaction;
                    # PostgreSQL's partial unique index independently protects
                    # concurrent application processes.
                    session.execute(update(Camera).where(Camera.is_active.is_(True)).values(is_active=False))
                    session.execute(update(Camera).where(Camera.id == camera_id).values(is_active=True))
                    session.commit()
                    session.expire_all()
                    active = session.get(Camera, camera_id)
                    assert active is not None
                    site_name = session.scalar(select(Site.name).where(Site.id == active.site_id)) or ""
                    return {"active_camera": _camera_dict(active, site_name, can_activate=True),
                            "can_activate": True, "reason": None}
            except HTTPException:
                raise
            except IntegrityError as exc:
                LOGGER.warning("Active-camera selection violated a registry constraint (%s)", type(exc).__name__)
                raise HTTPException(status_code=409, detail="Active camera selection conflicted with another update") from exc
            except SQLAlchemyError as exc:
                LOGGER.warning("Active-camera selection failed (%s)", type(exc).__name__)
                raise HTTPException(status_code=503, detail="Registry unavailable") from exc

    @router.get("/tracks", tags=["registry"])
    def list_tracks(
        response: Response,
        camera_id: UUID | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=_MAX_PAGE_SIZE),
        cursor: str | None = Query(default=None, min_length=1, max_length=512),
        session: Session = Depends(db_session),
    ) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        try:
            selected_camera_id = camera_id
            if selected_camera_id is None:
                selected_camera_id = session.scalar(
                    select(Camera.id).where(Camera.is_active.is_(True)).limit(1)
                )
            if selected_camera_id is None:
                return {"items": [], "next_cursor": None}
            if session.get(Camera, selected_camera_id) is None:
                raise HTTPException(status_code=404, detail="Camera not found")
            statement = select(VehicleTrack).where(VehicleTrack.camera_id == selected_camera_id)
            if cursor:
                cursor_time, cursor_id = _decode_cursor(cursor)
                statement = statement.where(
                    tuple_(VehicleTrack.started_at, VehicleTrack.id) < tuple_(cursor_time, cursor_id)
                )
            tracks = session.scalars(statement.order_by(desc(VehicleTrack.started_at), desc(VehicleTrack.id))
                                     .limit(limit + 1)).all()
            has_more = len(tracks) > limit
            page = tracks[:limit]
            from traffic_api.assessments import latest_for_tracks
            assessments=latest_for_tracks(session,[track.id for track in page])
            items = [{
                "id": str(track.id),
                "camera_id": str(track.camera_id),
                # These fields were added after the initial schema, so older
                # persisted tracks may legitimately have null values.
                "session_id": str(track.session_id) if track.session_id is not None else None,
                "source_track_id": int(track.source_track_id) if track.source_track_id is not None else None,
                "observed_label": track.observed_label,
                "started_at": _utc(track.started_at).isoformat(),
                "last_seen_at": _utc(track.last_seen_at).isoformat() if track.last_seen_at else None,
                "confidence": track.confidence,
                "observation_count": int(track.observation_count),
                "first_frame_id": int(track.first_frame_id) if track.first_frame_id is not None else None,
                "last_frame_id": int(track.last_frame_id) if track.last_frame_id is not None else None,
                "last_box": track.last_box,
                "end_reason": track.end_reason,
                "study_assessment": assessments.get(track.id),
            } for track in page]
            return {"items": items, "next_cursor": _encode_cursor(page[-1]) if has_more and page else None}
        except HTTPException:
            raise
        except SQLAlchemyError as exc:
            raise registry_unavailable(exc)

    @router.get('/tracks/{track_id}/assessments',tags=['registry'])
    def track_assessment_history(
        track_id: UUID,response: Response,
        limit: int=Query(default=25,ge=1,le=100),
        before_revision: int | None=Query(default=None,ge=1,le=2**63-1),
        session: Session=Depends(db_session),
    ):
        """Immutable model history; never substitutes predictions for reviews."""
        from traffic_api.models import StudyAssessment,AssessmentDelivery
        response.headers['Cache-Control']='no-store'
        try:
            if session.get(VehicleTrack,track_id) is None:
                raise HTTPException(status_code=404,detail='Track not found')
            statement=select(StudyAssessment).join(AssessmentDelivery).where(
                AssessmentDelivery.track_id==track_id,AssessmentDelivery.state=='attached')
            if before_revision is not None:
                statement=statement.where(StudyAssessment.assessment_revision<before_revision)
            events=session.scalars(statement.order_by(StudyAssessment.assessment_revision.desc()).limit(limit+1)).all()
            page=events[:limit]
            return {'items':[event.payload for event in page],
                    'next_before_revision':page[-1].assessment_revision if len(events)>limit and page else None}
        except SQLAlchemyError as exc:
            raise registry_unavailable(exc)

    return router
