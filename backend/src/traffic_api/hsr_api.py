"""Owner-only HSR operations. No remote or guest camera access."""

import sqlite3
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import hsr_schedule, hsr_survey, hsr_evidence_form
from .hsr_project import ClockCheck, ID, load_plan
from .hsr_counter import ingest_counter
from .hsr_storage import check_copy, require_export_space, with_storage


class Upload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    site_id: ID
    filename: str = Field(min_length=1, max_length=120)
    profile: str | None = Field(default=None, min_length=1, max_length=65536)
    csv: str = Field(min_length=1, max_length=16 * 1024**2)


class Schedule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool


class EvidenceUpload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    content: str = Field(min_length=1, max_length=8 * 1024**2)


def survey_router(home, control, headers):
    from .field_api import _Download, _prepared

    router = APIRouter(prefix="/hsr")

    @router.get("")
    def current(response: Response):
        response.headers.update(headers)
        active = False
        try:
            if (home / "field.sqlite3").is_file():
                with hsr_schedule.FieldStore(home).db() as db:
                    active = bool(hsr_schedule.armed(db))
            if not (home / "hsr.json").is_file():
                return dict(
                    configured=False,
                    scheduler_enabled=active,
                    message="Set up hsr.json in the private field folder.",
                )
            plan, config = load_plan(home)
            report = hsr_survey.collect(home, plan, config)[0]
            return with_storage(report, home, plan, config)
        except (OSError, ValueError, TypeError, KeyError, OverflowError, sqlite3.Error):
            return dict(
                configured=False,
                scheduler_enabled=active,
                message="Check hsr.json, camera assignments and the field catalog.",
            )

    @router.get("/evidence")
    def evidence():
        try:
            return JSONResponse(hsr_evidence_form.form(home), headers={
                **headers, "Content-Disposition": 'attachment; filename="HSR-review.json"',
            })
        except (ValueError, OSError, sqlite3.Error):
            raise HTTPException(409, "Check the survey plan before downloading its evidence form.") from None

    @router.post("/evidence", dependencies=[Depends(control)])
    def store_evidence(body: EvidenceUpload, response: Response):
        response.headers.update(headers)
        try:
            return {"message": hsr_evidence_form.apply_form(home, body.content.encode("utf-8"))}
        except ValidationError as exc:
            error = exc.errors(include_input=False)[0]
            location = ".".join(map(str, error["loc"])) or "project"
            raise HTTPException(422, f"Check {location} in the evidence form. {error['msg']}") from None
        except (OSError, sqlite3.Error, OverflowError, RecursionError, UnicodeError):
            raise HTTPException(409, "Check the survey location and evidence file.") from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @router.post("/tubes", dependencies=[Depends(control)])
    def upload(body: Upload, response: Response):
        response.headers.update(headers)
        try:
            data = body.csv.encode("utf-8")
            if len(data) > 16 * 1024**2:
                raise HTTPException(413, "Use a CSV up to 16 MiB.")
            if body.profile is not None:
                result = ingest_counter(home, body.site_id, data, body.filename, body.profile.encode("utf-8"))
            else:
                result = hsr_survey.ingest(home, body.site_id, data, body.filename)
            result["message"] = (
                "Already imported."
                if result["duplicate"]
                else f"Imported {result['rows']} tube observations."
            )
            if "counter" in result:
                audit = result["counter"]
                result["message"] += f" Checked {sum(audit['direction_quarters'].values())} direction intervals and {audit['total']} vehicles."
            return result
        except (ValidationError, OSError, sqlite3.Error, UnicodeError, OverflowError):
            raise HTTPException(409, "Check the private project configuration and tube storage.") from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @router.post("/clock-check", dependencies=[Depends(control)])
    def clock_check(body: ClockCheck, response: Response):
        response.headers.update(headers)
        try:
            return {"message": hsr_schedule.append_clock_check(home, body.model_dump())}
        except (ValidationError, OSError, sqlite3.Error, OverflowError):
            raise HTTPException(409, "Check the project, camera and clock log.") from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    @router.post("/schedule", dependencies=[Depends(control)])
    def schedule(body: Schedule, response: Response):
        response.headers.update(headers)
        try:
            return {"message": hsr_schedule.change(home, body.enabled)}
        except (ValidationError, OSError, sqlite3.Error, OverflowError):
            raise HTTPException(409, "Start the field service and verify the survey plan.") from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    def prepare(media, index):
        plan, config = load_plan(home)
        require_export_space(home, plan, config, media, index=index)
        archive = hsr_survey.package(home, media, index=index)
        try:
            check_copy(archive, home, config)
            return archive
        except BaseException:
            archive.close()
            raise

    @router.get("/package")
    def package(request: Request, media: bool = False, index: bool = False):
        if not (media and index):
            request.scope["desktop_audit_subject"] = "video-index" if index else "full-video" if media else "reports"
        name = "HSR-video-index.zip" if index else "HSR-survey.zip"
        return _Download(_prepared(prepare, media, index), name, "application/zip", headers)

    return router
