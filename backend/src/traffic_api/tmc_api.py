"""Desktop-only routes for saved-track recounts. Registered behind the Windows role gate."""

from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Path, Query, Response
from pydantic import BaseModel, ConfigDict, Field

from . import tmc_jobs
from .field_api import Scope, _prepared
from .field_store import CameraID

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Job = Annotated[str, Path(pattern=r"^[0-9a-f]{64}$")]
Mode = Literal[
    "all",
    "movement",
    "exception",
    "unstable",
    "pending",
    "accept",
    "reject",
    "unknown",
    "proposed",
    "recovered",
    "recovery",
    "lane_review",
]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Source(_Strict):
    source_id: Digest


class Submit(Source):
    plan: dict
    sensitivity: bool = False
    request_id: str | None = Field(default=None, max_length=36)


class Revision(_Strict):
    revision: int = Field(ge=0, lt=2**31)


class Reopen(Revision):
    request_id: str | None = Field(default=None, max_length=36)


class Decision(Revision):
    event_id: Digest
    decision: Literal["pending", "accept", "reject"]
    note: str = Field(max_length=1000)
    vehicle_class: str | None = Field(default=None, max_length=48)
    route_id: str | None = Field(default=None, max_length=64)
    entry_us: int | None = Field(default=None, ge=0, lt=2**53)
    exit_us: int | None = Field(default=None, ge=0, lt=2**53)


class Validation(Revision):
    fully_reviewed: bool
    reference: list[dict] = Field(max_length=100000)
    tolerance_ms: int = Field(ge=0, le=5000)


class Manual(Revision):
    session_id: str = Field(min_length=1, max_length=80)
    route_id: str = Field(min_length=1, max_length=64)
    vehicle_class: str = Field(min_length=1, max_length=48)
    entry_us: int = Field(ge=0, lt=2**53)
    exit_us: int = Field(ge=0, lt=2**53)
    note: str = Field(min_length=1, max_length=1000)


def tmc_router(home, access):
    router = APIRouter(prefix="/api/field/{camera_id}/tmc")

    @router.get("/source")
    def source(camera_id: CameraID, shift_id: Scope):
        return _prepared(tmc_jobs.inventory, home, camera_id, shift_id)

    @router.post("/suggest")
    def suggest(camera_id: CameraID, shift_id: Scope, data: Source):
        return _prepared(tmc_jobs.suggestions, home, camera_id, shift_id, data.source_id)

    @router.post("/jobs")
    def submit(camera_id: CameraID, shift_id: Scope, data: Submit):
        return _prepared(tmc_jobs.submit, home, camera_id, shift_id, data.model_dump())

    @router.get("/jobs/{job}")
    def status(camera_id: CameraID, shift_id: Scope, job: Job):
        return _prepared(tmc_jobs.detail, home, camera_id, shift_id, job)

    @router.get("/jobs/{job}/events")
    def events(
        camera_id: CameraID,
        shift_id: Scope,
        job: Job,
        cursor: int = Query(0, ge=0, le=2**31 - 1),
        mode: Mode = Query("all", alias="filter"),
        route_id: str | None = Query(None, max_length=64),
    ):
        return _prepared(tmc_jobs.page, home, camera_id, shift_id, job, cursor, mode, route_id)

    def update(camera, shift, job, action, data):
        return _prepared(
            tmc_jobs.update, home, camera, shift, job, action, data.model_dump(), access.reviewer
        )

    @router.post("/jobs/{job}/decisions")
    def save(camera_id: CameraID, shift_id: Scope, job: Job, data: Decision):
        return update(camera_id, shift_id, job, "decisions", data)

    @router.post("/jobs/{job}/validate")
    def validate(camera_id: CameraID, shift_id: Scope, job: Job, data: Validation):
        return update(camera_id, shift_id, job, "validate", data)

    @router.post("/jobs/{job}/manual")
    def add(camera_id: CameraID, shift_id: Scope, job: Job, data: Manual):
        return update(camera_id, shift_id, job, "manual", data)

    @router.post("/jobs/{job}/reopen")
    def reopen(camera_id: CameraID, shift_id: Scope, job: Job, data: Reopen):
        return _prepared(tmc_jobs.reopen, home, camera_id, shift_id, job, data.model_dump(), access.reviewer)

    @router.post("/jobs/{job}/retry")
    def retry(camera_id: CameraID, shift_id: Scope, job: Job, data: Revision):
        return _prepared(tmc_jobs.retry, home, camera_id, shift_id, job, data.revision)

    @router.post("/jobs/{job}/freeze")
    def freeze(camera_id: CameraID, shift_id: Scope, job: Job, data: Revision):
        return update(camera_id, shift_id, job, "freeze", data)

    def export(camera, shift, job, ledger):
        body = _prepared(tmc_jobs.download, home, camera, shift, job, ledger)
        try:
            access.require_permission("export")
        except PermissionError:
            raise HTTPException(403, "Export permission has changed.") from None
        ext = "json" if ledger else "xlsx"
        mime = (
            "application/json"
            if ledger
            else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        return Response(
            body,
            media_type=mime,
            headers={
                "Content-Disposition": f'attachment; filename="TMC-{camera}-{job[:12]}-draft.{ext}"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.get("/jobs/{job}/export")
    def workbook(camera_id: CameraID, shift_id: Scope, job: Job):
        return export(camera_id, shift_id, job, False)

    @router.get("/jobs/{job}/ledger")
    def ledger(camera_id: CameraID, shift_id: Scope, job: Job):
        return export(camera_id, shift_id, job, True)

    return router
