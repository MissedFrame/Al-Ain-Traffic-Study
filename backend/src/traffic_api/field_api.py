"""Owner-only bridge. No service creation, model loading or camera access from this module."""

import json
import sqlite3
import time
import subprocess
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, Query
from fastapi.responses import FileResponse, StreamingResponse

from .field_store import CameraID, Command, FieldStore, HEARTBEAT_LIMIT, binding, load_config
from .field_preview import fresh_at, read_frame
from . import field_export as exports
from .field_workload import WorkloadBusy


Scope = Annotated[str, Query(min_length=1, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")]


def _prepared(function, *args):
    try:
        return function(*args)
    except (exports.NotReady, WorkloadBusy) as error:
        raise HTTPException(409, str(error)) from None
    except (
        sqlite3.Error,
        OSError,
        ValueError,
        RuntimeError,
        KeyError,
        TypeError,
        OverflowError,
        subprocess.SubprocessError,
    ):
        raise HTTPException(
            409, "Cannot verify field evidence. Check the archive and available space."
        ) from None


class _Download(StreamingResponse):
    """Never hold a database transaction for the lifetime of a download."""

    def __init__(self, file, name, media_type, headers):
        self.file = file
        size = file.seek(0, 2)
        file.seek(0)
        super().__init__(
            iter(lambda: file.read(65536), b""),
            media_type=media_type,
            headers={
                **headers,
                "Content-Length": str(size),
                "Content-Disposition": f'attachment; filename="{name}"',
            },
        )

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.file.close()


def _preview_at(home, cid):
    return fresh_at(home / "preview" / f"{cid}.jpg")


def status(home, *, monitor=True):
    try:
        config = load_config(home)
    except FileNotFoundError:
        return dict(
            configured=False,
            online=False,
            message="Set up data/field/cameras.json to use field cameras.",
            cameras=[],
        )
    except (ValueError, OSError):
        return dict(
            configured=False, online=False, message="Check the private field configuration.", cameras=[]
        )
    store = FieldStore(home)
    offline = "Check the field recorder. The last saved status may be stale."
    try:
        with store.db() as db:
            # Read the heartbeat and its entire camera fleet from one publication.
            db.execute("BEGIN")
            service = db.execute("SELECT * FROM service WHERE id=1").fetchone()
            if service and not config.matches_catalog(service["config"], offline=service["updated"] == 0):
                return dict(
                    configured=True,
                    online=False,
                    message="Restore the active configuration or stop the field task before changing it.",
                    cameras=[],
                )
            online = bool(service and service["updated"] != 0 and 0 <= time.time() - service["updated"] < HEARTBEAT_LIMIT)
            cameras = []
            # Same peak bitrate, reserve and headroom used for recorder admission.
            peak = sum(cam.max_mbps for cam in config.cameras) * 125000 * 1.2
            for s in config.cameras:
                row = db.execute(
                    "SELECT snapshot, source, until, enabled FROM controls WHERE camera=?", (s.camera_id,)
                ).fetchone()
                # Restore deliberately clears the live snapshot. Only a matching,
                # explicitly offline, disarmed catalog can supply a review entry.
                # Keep it distinct from telemetry and never manufacture health data.
                if (row and row["snapshot"] is None and service and service["updated"] == 0
                        and row["until"] == 0 and row["enabled"] == 0
                        and row["source"] == binding(s, config.archive_root(home))):
                    count = db.execute("SELECT count(*) FROM segments WHERE camera=?", (s.camera_id,)).fetchone()[0]
                    if count:
                        cameras.append(dict(
                            camera_id=s.camera_id, name=s.name, segments=count, catalog_only=True,
                            state="stopped", desired_running=False, preview=False, until=None,
                            analysis=dict(enabled=False, state="offline"),
                        ))
                elif row and row["snapshot"]:
                    data = json.loads(row["snapshot"])
                    if online:
                        data["published_at"] = service["updated"]
                    if monitor:
                        data.update(segment_seconds=config.segment_seconds, latest_clip=None,
                                    archive_remaining_seconds=None, preview_at=None,
                                    preview_configured=bool(s.sub))
                    if monitor and online:
                        free = data.get("free_bytes")
                        if free is not None:
                            data["archive_remaining_seconds"] = max(
                                0, int((free - config.reserve_gib * 1024**3) / peak)
                            )
                        if data.get("preview_running", data.get("preview")):
                            data["preview_at"] = _preview_at(home, s.camera_id)
                        data["preview"] = bool(data["preview_at"])
                        if data.get("epoch") and data.get("state") == "recording":
                            clip = db.execute(
                                "SELECT id,started,seconds FROM segments WHERE camera=? AND epoch=? "
                                "AND origin='live' ORDER BY seq DESC LIMIT 1", (s.camera_id, data["epoch"])
                            ).fetchone()
                            if clip:
                                data["latest_clip"] = dict(clip)
                    if not online:
                        data["analysis"].pop("scene_profile", None)
                        if s.scene_profile:
                            data["analysis"]["scene_profile"] = s.scene_profile
                        data.update(preview=False, desired_running=False, state="stopped", until=None)
                        data["analysis"].update(
                            enabled=False,
                            state="offline",
                            worker_message=None,
                            worker_state="cold",
                            worker_pool_size=len(config.workers) + int(config.local_worker),
                            worker_pool_online=None,
                            worker_pool_unavailable=None,
                            worker_processing_fps=None,
                            worker_camera_count=None,
                            capacity_profile=config.capacity_profile,
                            compact_prepare=config.compact_prepare,
                            detector_backend=config.detector_backend,
                            batch_size=config.batch_size,
                            requests=config.requests,
                            crossing_review=config.crossing_review,
                        )
                    cameras.append(data)
            online = online and len(cameras) == len(config.cameras)
            return dict(
                configured=True,
                online=online,
                message=service["message"] if online else offline,
                cameras=cameras,
            )
    except (sqlite3.Error, OSError, ValueError):
        return dict(configured=True, online=False, message=offline, cameras=[])


def field_router(home, local, control):
    router = APIRouter(prefix="/api/field", dependencies=[Depends(local)])
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}

    from .hsr_api import survey_router

    router.include_router(survey_router(home, control, headers))

    @router.get("")
    def current(response: Response):
        response.headers.update(headers)
        return dict(status(home), hsr_project=(home / "hsr.json").is_file())

    @router.post("/control", dependencies=[Depends(control)], status_code=202)
    def request(command: Command):
        try:
            request_id = FieldStore(home).control(load_config(home), command)
        except WorkloadBusy as error:
            raise HTTPException(409, str(error)) from None
        except KeyError:
            raise HTTPException(404, "Unknown field camera.") from None
        except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
            if isinstance(exc, ValueError) and str(exc).startswith("Insufficient free space"):
                raise HTTPException(
                    409, "Insufficient free space. The recording request was rejected."
                ) from None
            raise HTTPException(
                409, "Field service unavailable. Check its configuration and task status."
            ) from None
        return {"accepted": True, "request_id": request_id}

    def camera(cid, *, active=False):
        report = status(home, monitor=False)
        if active and not report["online"]:
            raise HTTPException(404, "Field service offline.")
        for entry in report["cameras"]:
            if entry["camera_id"] == cid:
                return entry
        raise HTTPException(404, "Unknown field camera.")

    @router.get("/{camera_id}/preview")
    def preview(camera_id: CameraID):
        entry = camera(camera_id, active=True)
        if entry.get("preview_running", entry["preview"]):
            data = read_frame(home / "preview" / f"{camera_id}.jpg")
            if data:
                return Response(data, media_type="image/jpeg", headers=headers)
        raise HTTPException(404, "No recent preview.")

    @router.get("/{camera_id}/focus/{clip_id}")
    def focus(camera_id: CameraID, clip_id: int):
        """Allow range playback of an indexed MP4 only during its own active recording epoch."""
        from .field_media_archive import sealed_preview

        current = camera(camera_id, active=True)
        if current.get("state") == "recording" and current.get("epoch") and 0 < clip_id < 2**63:
            try:
                config = load_config(home)
                with FieldStore(home).db() as db:
                    row = db.execute(
                        "SELECT seq,sha FROM segments WHERE id=? AND camera=? AND epoch=? AND origin='live'",
                        (clip_id, camera_id, current["epoch"]),
                    ).fetchone()
                if row:
                    path = sealed_preview(config.archive_root(home) / camera_id, current["epoch"],
                                          row["seq"], row["sha"])
                    return FileResponse(path, media_type="video/mp4", headers=headers)
            except (OSError, ValueError, sqlite3.Error):
                pass
        raise HTTPException(404, "No sealed recording available for this session.")

    @router.get("/{camera_id}/export")
    def export(camera_id: CameraID):
        camera(camera_id)
        return _Download(
            _prepared(exports.provisional, home, camera_id),
            f"{camera_id}-provisional.ndjson",
            "application/x-ndjson",
            headers,
        )

    @router.get("/{camera_id}/shifts")
    def shifts(camera_id: CameraID, response: Response):
        camera(camera_id)
        response.headers.update(headers)
        return {"items": _prepared(exports.shifts, home, camera_id)}

    @router.get("/{camera_id}/package")
    def package(camera_id: CameraID, shift_id: Scope):
        camera(camera_id)
        return _Download(
            _prepared(exports.package, home, camera_id, shift_id),
            f"{camera_id}-{shift_id}-closeout.zip",
            "application/zip",
            headers,
        )

    @router.get("/{camera_id}/review")
    def review(
        camera_id: CameraID,
        shift_id: Scope,
        response: Response,
        cursor: int = Query(default=0, ge=0, le=2**31 - 1),
    ):
        camera(camera_id)
        response.headers.update(headers)
        return _prepared(exports.review_page, home, camera_id, shift_id, cursor)

    @router.get("/{camera_id}/review/frame")
    def frame(
        camera_id: CameraID, shift_id: Scope, session_id: Scope, track_id: int = Query(gt=0, le=2**63 - 1)
    ):
        camera(camera_id)
        return Response(
            _prepared(exports.review_frame, home, camera_id, shift_id, session_id, track_id),
            media_type="image/jpeg",
            headers=headers,
        )

    @router.post("/{camera_id}/review", dependencies=[Depends(control)])
    def decide(camera_id: CameraID, decision: exports.Decision, response: Response):
        camera(camera_id)
        response.headers.update(headers)
        return _prepared(exports.save_label, home, camera_id, decision)

    return router
