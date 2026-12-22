"""Desktop HSR project library. Creation is exclusive, and activation never arms capture."""

from datetime import datetime, timedelta
import json
import math
import os
from pathlib import Path, PureWindowsPath
import re
import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from dataset_tools.paths import _absolute_path_without_reparse
from .field_media_archive import _regular
from .field_movements import counting_line
from .field_store import FieldConfig
from .hsr_atc import project_directory
from .hsr_project import DUBAI, MAX_PLAN_BYTES, Project, load_plan, register, template
from .hsr_storage import storage_report
from .hsr_survey import routes

_SETTINGS = ("relay_port", "segment_seconds", "reserve_gib", "shift_hours", "defer_analysis_during_capture", "cameras")
_PLAN = ("name", "project_id", "atc_start", "tmc_tuesday", "holidays", "calendar_confirmed",
         "adr_weekend", "weekend_reference", "sync_limit_ms", "sync_valid_hours", "clock_checks", "mapping", "sites")
_MAX_REQUEST = 256 * 1024


def _valid_id(key):
    return (isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,47}", key)
            and not PureWindowsPath(key).is_reserved())


def _summary(home, plan, config):
    cameras = {s.camera_id: s for s in config.cameras} if config else {}
    video = [s for s in plan.sites if s.camera_id]
    storage = storage_report(home, plan, config)
    raw = storage["planned_bytes"]
    problems = plan.problems(config)
    if not plan.mapping.tube_classes or not plan.mapping.approval_reference:
        problems.append("Class mapping requires approved tube codes and a reference before delivery.")
    if not plan.full_scope and not plan.pilot_start:
        problems.append("Partial site register. Check scope before submitting this survey.")
    return {
        "project_id": plan.project_id,
        "name": plan.name if "://" not in plan.name and "@" not in plan.name else plan.project_id,
        "atc_start": plan.atc_start,
        "tmc_tuesday": plan.tmc_tuesday,
        "links": len(plan.sites) - len(video),
        "turning": sum(s.kind == "TMC" for s in video),
        "weaving": sum(s.kind == "OD" for s in video),
        "cameras": len(cameras),
        "full_scope": plan.full_scope,
        "pilot": bool(plan.pilot_start),
        "raw_gb": round(raw / 1e9, 1),
        "budget_gib": math.ceil(raw * 1.2 / 2**30) + (config.reserve_gib if config else 0),
        "storage": storage,
        "problems": problems,
    }


def _read(home, *, managed=False):
    _absolute_path_without_reparse(home)
    _regular(home / "hsr.json")
    if managed or (home / "cameras.json").exists():
        _regular(home / "cameras.json")
    plan, config = load_plan(home)
    if managed and (not _valid_id(home.name) or plan.project_id != home.name or not config
                    or config.archive or config.workers or not config.local_worker):
        raise ValueError("Invalid library entry")
    return _summary(home, plan, config)


def _template():
    today = datetime.now(DUBAI).date()
    monday = today + timedelta(days=(-today.weekday()) % 7)
    plan, config = template(monday)
    settings = config.model_dump(include=set(_SETTINGS))
    # No copied URLs, passwords, credentials or automatically activated placeholders.
    for camera in settings["cameras"]:
        camera.update(main="", sub=None)
    settings.update(shift_hours=4)
    return {"plan": plan.model_dump(mode="json", include=set(_PLAN)), "settings": settings}


def _check(body):
    # The standard FastAPI validation response contains original inputs. Parse privately
    # and surface only known field names or the camera position on a rejected request.
    try:
        data = json.loads(body)
        if (not isinstance(data, dict) or set(data) != {"plan", "settings"}
                or not isinstance(data["plan"], dict) or set(data["plan"]) - set(_PLAN)
                or not isinstance(data["settings"], dict) or set(data["settings"]) - set(_SETTINGS)):
            raise ValueError
        plan = Project.model_validate_json(json.dumps(data["plan"]))
        if not _valid_id(plan.project_id) or plan.atc_start.weekday() != 0:
            raise HTTPException(422, "Choose a safe project ID and a Monday for the seven-day tube count.")
        if any("://" in t or "@" in t for t in [plan.name, *(s.name for s in plan.sites)]):
            raise HTTPException(422, "Use project and site names without addresses or account details.")
        config = FieldConfig.model_validate_json(json.dumps(data["settings"]))
        known = {item["id"]: item["kind"] for item in register()}
        if any(known.get(s.id) != s.kind for s in plan.sites):
            raise HTTPException(422, "Choose sites from the HSR register.")
        sites = {s.camera_id: s for s in plan.sites if s.camera_id}
        if set(sites) != {c.camera_id for c in config.cameras}:
            raise HTTPException(422, "Each selected video site requires a distinct camera.")
        for i, camera in enumerate(config.cameras, 1):
            site = sites[camera.camera_id]
            if (site.id != camera.site or not routes(camera)
                    or camera.movement["kind"] != ("turning" if site.kind == "TMC" else "weaving")
                    or not counting_line(camera.line)):
                raise HTTPException(422, f"Check the site, counting line and movement routes for camera {i}.")
        if len(config.model_dump_json().encode()) > 65536 or len(plan.model_dump_json().encode()) > MAX_PLAN_BYTES:
            raise HTTPException(422, "The camera or survey configuration exceeds the recorder file limit.")
        # Validate clock history against the original camera measurement before publishing files.
        plan.problems(config)
        return plan, config
    except ValidationError as exc:
        loc = exc.errors(include_input=False, include_context=False, include_url=False)[0]["loc"]
        if len(loc) > 1 and loc[0] in {"sites", "cameras"} and isinstance(loc[1], int):
            if loc[0] == "cameras":
                hint = ("Use distinct private IPv4 RTSP addresses." if len(loc) > 2 and loc[2] in ("main", "sub")
                        else "Check gates, routes, calibration and stream settings.")
                raise HTTPException(422, f"Camera {loc[1] + 1}. {hint}") from None
            raise HTTPException(422, f"Check site {loc[1] + 1} and its directions or assignment.") from None
        raise HTTPException(422, "Check dates, site IDs, mappings, unique camera assignments and stream addresses.") from None
    except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
        raise HTTPException(422, "Check the HSR calendar, site register, class mapping and camera plan.") from None


def _save(library, plan, config):
    try:
        project_directory(library)
        destination = library / plan.project_id
        # mkdir is the reservation. Never use exist_ok on a project directory and
        # write cameras.json last so a partial project cannot be opened.
        destination.mkdir(mode=0o700)
        _absolute_path_without_reparse(destination)
        for name, data in [
            ("tube-header.csv", "link_id,start_local,direction,vehicle_class,count\n"),
            ("hsr.json", plan.model_dump_json()),
            ("cameras.json", config.model_dump_json()),
        ]:
            with (destination / name).open("xb") as stream:
                stream.write(data.encode())
        return _read(destination, managed=True)
    except FileExistsError:
        raise HTTPException(409, "This project ID is already in use. Choose a new ID.") from None
    except (ValueError, OSError, sqlite3.Error):
        raise HTTPException(409, "Could not write the project. Check library access, storage and project ID.") from None


def project_router(home: Path, library: Path, control, select=None):
    router = APIRouter(prefix="/api/desktop/projects")
    write = [Depends(control)]

    @router.get("")
    def index():
        current = None
        if (home / "hsr.json").is_file():
            try:
                current = _read(home)
            except (ValueError, OSError, OverflowError, sqlite3.Error):
                pass
        entries = []
        skipped = 0
        try:
            if os.path.lexists(library):
                for child in _absolute_path_without_reparse(library).iterdir():
                    if not _valid_id(child.name):
                        continue
                    try:
                        entries.append({**_read(child, managed=True), "current": child == home})
                    except (ValueError, OSError, OverflowError, sqlite3.Error):
                        skipped += 1
        except (ValueError, OSError):
            raise HTTPException(409, "The local project library is unavailable.") from None
        entries.sort(key=lambda row: (row["atc_start"], row["project_id"]), reverse=True)
        return dict(current=current, entries=entries, skipped=skipped, can_open=select is not None)

    @router.get("/template")
    def starter():
        return _template()

    async def parse(request):
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > _MAX_REQUEST:
                raise HTTPException(413, "Reduce the survey or camera configuration size.")
            body.extend(chunk)
        plan, config = _check(body)
        request.scope["desktop_audit_subject"] = plan.project_id
        return plan, config

    @router.post("/validate", dependencies=write)
    async def validate(request: Request):
        plan, config = await parse(request)
        if os.path.lexists(library / plan.project_id):
            raise HTTPException(409, "This project ID is already in use. Choose a new ID.")
        return await run_in_threadpool(_summary, library / plan.project_id, plan, config)

    @router.post("", dependencies=write, status_code=201)
    async def create(request: Request):
        plan, config = await parse(request)
        return await run_in_threadpool(_save, library, plan, config)

    @router.post("/{project_id}/open", dependencies=write)
    def launch(project_id: str):
        if select is None:
            raise HTTPException(409, "Switching projects is unavailable in this session.")
        if not _valid_id(project_id):
            raise HTTPException(404, "Project unavailable.")
        target = library / project_id
        try:
            _read(target, managed=True)
            if target == home:
                raise HTTPException(409, "This project is already open.")
            select(target)
        except (ValueError, OSError, RuntimeError, OverflowError, sqlite3.Error):
            raise HTTPException(409, "Cannot open this project. Check its configuration and local permissions.") from None
        return {"opened": project_id}

    return router
