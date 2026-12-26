"""Versioned, setup-only edits of survey evidence. Never edit camera endpoints or recordings."""
from contextlib import ExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
from uuid import uuid4

from .field_export import _check_idle
from .field_media_archive import _regular
from .field_store import FieldStore
from .hsr_project import MAX_PLAN_BYTES, Project, load_plan
from .hsr_schedule import armed
from .hsr_survey import routes
from .tmc_itc import SITES


_LOCATION_FIELDS = {"latitude", "longitude", "field_notes"}


def _location(site):
    details = site.model_dump(include=_LOCATION_FIELDS)
    if site.camera_id and site.id in SITES:
        # Do not prefill a proposed assignment. An operator must supply the
        # actual register reference and drawing, especially for F02 and F09.
        details["tmc_point"] = site.tmc_point.model_dump() if site.tmc_point else None
    return details


def _snapshot(home):
    path = home / "hsr.json"
    _regular(path)
    plan, config = load_plan(home)
    original = path.read_bytes()
    if Project.model_validate_json(original.decode("utf-8-sig")) != plan:
        raise ValueError("Survey plan changed. Refresh the evidence form.")
    return plan, config, original


def form(home):
    plan, _, original = _snapshot(home)
    return dict(project_id=plan.project_id, revision=sha256(original).hexdigest(),
                **plan.model_dump(mode="json", include={"mapping", "itc", "od_review"}),
                locations={site.id: _location(site) for site in plan.sites})


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON fields in survey evidence")
    return result


def apply_form(home, content):
    if not content or len(content) > MAX_PLAN_BYTES:
        raise ValueError("Supply a completed survey evidence form up to 8 MiB")
    data = json.loads(content.decode("utf-8-sig"), object_pairs_hook=_unique)
    if not isinstance(data, dict) or set(data) != {
        "project_id", "revision", "mapping", "itc", "od_review", "locations"
    }:
        raise ValueError("Use the evidence form downloaded for this survey")
    path = home / "hsr.json"
    with ExitStack() as stack:
        db = None
        if (home / "field.sqlite3").exists():
            db = stack.enter_context(FieldStore(home).db())
            db.execute("BEGIN IMMEDIATE")
            if armed(db):
                raise ValueError("Disarm the survey before changing evidence")
        plan, config, original = _snapshot(home)
        if data["project_id"] != plan.project_id or data["revision"] != sha256(original).hexdigest():
            raise ValueError("Wrong project or stale evidence form. Download the latest version.")
        cameras = {c.camera_id: c for c in config.cameras} if config else {}
        if db is not None:
            for cid in cameras:
                _check_idle(db, cid)
        if not isinstance(data["locations"], dict) or set(data["locations"]) != {s.id for s in plan.sites}:
            raise ValueError("Retain each site in the evidence form")
        raw = plan.model_dump(mode="json")
        for site in raw["sites"]:
            details = data["locations"][site["id"]]
            fields = _LOCATION_FIELDS
            if site.get("camera_id") and site["id"] in SITES:
                fields = fields | {"tmc_point"}
            # Older forms have no tmc_point field. Omitting it must preserve
            # an existing verified assignment. An explicit null clears it.
            if not isinstance(details, dict) or set(details) not in (_LOCATION_FIELDS, fields):
                raise ValueError("Keep the location fields supplied for each site in the downloaded form")
            site.update(details)
        for name in ("mapping", "itc", "od_review"):
            if isinstance(raw[name], dict) and (
                not isinstance(data[name], dict) or set(raw[name]) != set(data[name])
            ):
                raise ValueError("Retain the fields in the downloaded evidence form")
            raw[name] = data[name]
        updated = Project.model_validate_json(json.dumps(raw, allow_nan=False))
        for old, new in zip(plan.sites, updated.sites, strict=True):
            point = new.tmc_point
            if point is None or point == old.tmc_point:
                continue
            expected = "OD" if SITES[new.id]["kind"] == "weaving" else "TMC"
            if new.kind != expected:
                raise ValueError(f"Check the survey method for {new.id} against the TTM register")
            if point.gate_arms:
                spec = cameras.get(new.camera_id)
                movement = spec.movement if spec and spec.site == new.id else None
                if not movement or not point.gate_arms.keys() <= {gate["name"] for gate in movement["gates"]}:
                    raise ValueError(f"Use gate names from the recorded camera layout for {new.id}")
        if "CAR" in plan.mapping.video_classes and "CAR" not in updated.mapping.video_classes:
            raise ValueError("A detailed project cannot be downgraded to legacy video classes")
        paths = {s.id: routes(cameras.get(s.camera_id)) for s in plan.sites if s.camera_id}
        if any(r.location_id in paths and r.movement not in paths[r.location_id].values()
               for r in updated.itc.count_checks):
            raise ValueError("Choose a scheduled movement ID for each independent count")
        if any((r.origin, r.destination) not in paths[r.location_id] for r in updated.od_review):
            raise ValueError("Choose a configured weaving path")
        if updated == plan:
            return "Evidence form is unchanged."
        payload = updated.model_dump_json(indent=2).encode("utf-8")
        if len(payload) > MAX_PLAN_BYTES:
            raise ValueError("Updated survey plan exceeds the 8 MiB limit")
        with tempfile.NamedTemporaryFile(dir=home, delete=False) as tmp:
            temp = Path(tmp.name)
            stack.callback(temp.unlink, missing_ok=True)
            tmp.write(payload)
            tmp.flush()
            os.fsync(tmp.fileno())
        if (plan, config, original) != _snapshot(home):
            raise ValueError("Survey plan changed. Download the latest form.")
        with (home / f"hsr-before-{uuid4().hex}.json").open("xb") as backup:
            backup.write(original)
            backup.flush()
            os.fsync(backup.fileno())
        os.replace(temp, path)
    return "Saved survey evidence and retained the previous plan. ITC acceptance remains external."
