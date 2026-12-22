"""Opt-in local camera scheduling. Never issue commands to physical tube devices."""

from contextlib import ExitStack, nullcontext
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
from uuid import uuid4

from .field_store import FieldStore, HEARTBEAT_LIMIT
from .field_workload import capture, WorkloadBusy
from .hsr_project import MAX_PLAN_BYTES, ClockCheck, Project, clock_windows, load_plan


def reset(db):
    db.execute("CREATE TABLE IF NOT EXISTS hsr_arm(id INTEGER PRIMARY KEY,token TEXT,arm TEXT)")
    db.execute("""CREATE TABLE IF NOT EXISTS hsr_runs(
        arm TEXT,camera TEXT,opening REAL,ending REAL,shift TEXT,
        PRIMARY KEY(arm,camera,opening))""")
    if "clock" not in {r[1] for r in db.execute("PRAGMA table_info(hsr_runs)")}:
        db.execute("ALTER TABLE hsr_runs ADD COLUMN clock TEXT")
    # Restoring or restarting an unattended recorder always requires explicit re-arming.
    db.execute("DELETE FROM hsr_arm")


def armed(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='hsr_arm' AND type='table'").fetchone():
        return db.execute("SELECT token,arm FROM hsr_arm WHERE id=1").fetchone()


def _stop(db, arm):
    db.execute(
        """UPDATE controls SET until=0,action='stop',request_id=? WHERE until>0 AND
        EXISTS(SELECT 1 FROM hsr_runs r WHERE r.arm=? AND r.camera=controls.camera
        AND r.shift=controls.shift_id)""",
        (str(uuid4()), arm),
    )
    db.execute("DELETE FROM hsr_arm WHERE arm=?", (arm,))


def change(home: Path, enabled: bool, now=None):
    now = time.time() if now is None else now
    if enabled:
        from .hsr_storage import require_recording_space

        plan, config = load_plan(home)
        errors = plan.problems(config, include_clock=False)
        if errors:
            raise ValueError(errors[0])
        if not any(end > now for _, _, end in deadlines(plan, config)):
            raise ValueError("No remaining survey windows.")
        if not ready_windows(plan, config, now):
            raise ValueError("Measure the clock for all cameras in the next survey window before arming.")
        require_recording_space(home, plan, config, now)
    with capture() if enabled else nullcontext(), FieldStore(home).db() as db:
        db.execute("BEGIN IMMEDIATE")
        active = armed(db)
        if not enabled:
            if active:
                _stop(db, active["arm"])
            return "Schedule disarmed. Scheduled recording stops. Analysis can drain."
        service = db.execute("SELECT * FROM service WHERE id=1").fetchone()
        if (
            not service
            or service["config"] != config.fingerprint
            or not 0 <= now - service["updated"] < HEARTBEAT_LIMIT
        ):
            raise ValueError("Start Field Cameras with the current configuration.")
        if active:
            raise ValueError("Disarm the current schedule first.")
        if (plan, config) != load_plan(home):
            raise ValueError("Survey changed, refresh before arming.")
        db.execute("INSERT INTO hsr_arm VALUES(1,?,?)", (plan.token(config), str(uuid4())))
        return "Schedule armed through consecutive calibrated windows or a service restart."


def _windows(plan, config):
    cameras = {s.camera_id: s for s in config.cameras}
    for site in plan.sites:
        if site.camera_id:
            for window in clock_windows(plan, site, cameras[site.camera_id]):
                yield site.camera_id, window


def deadlines(plan, config):
    for cid, window in _windows(plan, config):
        yield cid, window.opening, window.ending


def ready_windows(plan, config, now):
    """Never silently skip a pending uncalibrated site or rely on a future observation."""
    pending = [(cid, w) for cid, w in _windows(plan, config) if w.ending > now]
    if not plan.pilot_start and any(w.checked_at and datetime.fromisoformat(w.checked_at).timestamp() > now
                                    for _, w in pending):
        return {}
    stop = min((w.start for _, w in pending if not w.valid), default=None)
    return {(cid, w.opening, w.ending): w for cid, w in pending if stop is None or w.start < stop}


def append_clock_check(home, check: dict, now=None):
    """Serialize with arm/control requests. The camera binding and sealed media stay unchanged."""
    from .field_export import _check_idle
    from .field_media_archive import _regular

    item = ClockCheck.model_validate(check)
    path = home / "hsr.json"
    with FieldStore(home).db() as db:
        db.execute("BEGIN IMMEDIATE")
        now = time.time() if now is None else now
        if armed(db):
            raise ValueError("Disarm the schedule before appending a clock measurement.")
        if datetime.fromisoformat(item.sync_checked_at).timestamp() > now:
            raise ValueError("A clock measurement cannot be in the future.")
        _regular(path)
        plan, config = load_plan(home)
        service = db.execute("SELECT config FROM service WHERE id=1").fetchone()
        if not config or not service or service["config"] != config.fingerprint:
            raise ValueError("Initialize the recorder with the current camera configuration first.")
        for spec in config.cameras:
            _check_idle(db, spec.camera_id)
        spec = next((c for c in config.cameras if c.camera_id == item.camera_id), None)
        site = next((s for s in plan.sites if s.camera_id == item.camera_id), None)
        if not spec or not site or spec.site != site.id or not spec.calibration_id:
            raise ValueError("Select an assigned camera with a calibrated gate plan.")
        updated = plan.model_copy(update={"clock_checks": [*plan.clock_checks, item]})
        raw = updated.model_dump_json(indent=2).encode("utf-8")
        if len(raw) > MAX_PLAN_BYTES:
            raise ValueError("The survey plan exceeds the recording service limit.")
        updated = Project.model_validate_json(raw)
        before = clock_windows(plan, site, spec)
        after = clock_windows(updated, site, spec)
        changed = [(a, b) for a, b in zip(before, after, strict=True) if a != b]
        if not changed or not changed[0][1].valid:
            raise ValueError("The measurement must cover an upcoming recording window.")
        first = min(min(a.opening, b.opening) for a, b in changed)
        if first <= now:
            raise ValueError("A clock change cannot revise a past or active window.")
        # Also refuse preexisting or imported media dated ahead of the workstation.
        if db.execute("""SELECT 1 FROM segments WHERE camera=? AND
                         (julianday(started) IS NULL OR (julianday(started)-2440587.5)*86400+seconds >= ?)
                         LIMIT 1""", (item.camera_id, first)).fetchone():
            raise ValueError("This clock change could affect previously recorded media.")
        target = None
        try:
            with tempfile.NamedTemporaryFile(dir=home, delete=False) as tmp:
                target = Path(tmp.name)
                tmp.write(raw)
                tmp.flush()
                os.fsync(tmp.fileno())
            if (plan, config) != load_plan(home):
                raise ValueError("Survey changed, refresh before recording a clock measurement.")
            os.replace(target, path)
        finally:
            if target:
                target.unlink(missing_ok=True)
    return "Clock measurement saved. Check the upcoming windows before re-arming."


def advance(store, config, now, *, upcoming=None):
    """The arm token and shift records share the transaction with operator controls."""
    from .field_service import ensure_capacity

    with ExitStack() as stack, store.db() as db:
        active = armed(db)
        if not active:
            return
        token, arm = active
        try:
            plan, disk_config = load_plan(store.home)
            valid = disk_config and token == plan.token(config) == plan.token(disk_config)
            windows = ready_windows(plan, config, now) if valid else {}
        except (OSError, ValueError, OverflowError, KeyError):
            windows = {}
        if not windows:
            db.execute("BEGIN IMMEDIATE")
            _stop(db, arm)
            return "Schedule disarmed. Check the survey dates, clock validity and configuration before re-arming."
        if upcoming is not None:
            upcoming.update(cid for cid, start, _ in windows if now < start <= now + 90)
        due = [
            w
            for w in windows
            if w[1] <= now < w[2]
            and not db.execute(
                "SELECT 1 FROM hsr_runs WHERE arm=? AND camera=? AND opening=?", (arm, w[0], w[1])
            ).fetchone()
        ]
        if not due:
            return
        stack.enter_context(capture())
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM hsr_arm WHERE arm=?", (arm,)).fetchone():
            return
        proposed = {r["camera"]: dict(r) for r in db.execute("SELECT camera,until FROM controls")}
        for cid, start, end in due:
            # Adopt no pre-existing manual recording, even if the operator later stops it.
            shift = str(uuid4()) if proposed[cid]["until"] <= now else None
            added = db.execute(
                "INSERT OR IGNORE INTO hsr_runs(arm,camera,opening,ending,shift,clock) VALUES(?,?,?,?,?,?)",
                (arm, cid, start, end, shift, json.dumps(windows[cid, start, end].evidence())),
            )
            if shift and added.rowcount:
                proposed[cid]["until"] = end
                db.execute(
                    """UPDATE controls SET request_id=?,shift_id=?,action='record_analyze',
                    until=?,enabled=1,error=NULL WHERE camera=?""",
                    (str(uuid4()), shift, end, cid),
                )
        ensure_capacity(config, store.home, proposed, now)


def tick(store, config, *, upcoming=None):
    try:
        return advance(store, config, time.time(), upcoming=upcoming)
    except WorkloadBusy as exc:
        return str(exc)
    except (OSError, sqlite3.Error, ValueError, OverflowError, KeyError):
        return "Survey start pending. Check disk reserve, plan and catalog availability."
