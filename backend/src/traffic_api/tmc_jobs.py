"""Revisioned TMC drafts, scoped to one field home. No writes to source evidence."""

from __future__ import annotations

from collections import Counter, OrderedDict
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import logging
import os
import sqlite3
import threading
import time
from uuid import UUID, uuid4

from . import field_export as field
from . import tmc_itc
from .tmc_geometry import lane_policy
from .tmc_source import Clock, NotReady, Source, check, digest, encode, recount, stamp

# Include crossing recovery and class evidence in the job identity. A previously
# reviewed or frozen draft must remain addressable with its original event set.
POLICY = "directed-gates-4"
DATABASE = "tmc.sqlite3"
_LOG = logging.getLogger(__name__)
# Persist the FIFO backlog in each home. Only the active worker count is
# bounded; a busy camera must not lock out a different layout or shift.
_WORKERS = 2
_DISPATCH = threading.Lock()
_PENDING = OrderedDict()
_ACTIVE_HOMES = Counter()
_RUNNING = set()
_WORKING = 0
_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, camera TEXT, shift TEXT, source TEXT, created TEXT,
    spec TEXT, status TEXT, progress INTEGER, attempt TEXT, updated REAL, error TEXT,
    revision INTEGER DEFAULT 0, context TEXT, quality TEXT, summary TEXT, validation TEXT,
    frozen_digest TEXT);
CREATE INDEX IF NOT EXISTS job_scope ON jobs(camera,shift,source,created);
CREATE INDEX IF NOT EXISTS job_queue ON jobs(status,updated);
CREATE TABLE IF NOT EXISTS events (
    job TEXT, id TEXT, position INTEGER, kind TEXT, unstable INTEGER, route TEXT,
    decision TEXT, original TEXT, current TEXT, PRIMARY KEY(job,id));
CREATE INDEX IF NOT EXISTS event_order ON events(job,position);
CREATE TABLE IF NOT EXISTS history (
    job TEXT, revision INTEGER, saved TEXT, reviewer TEXT, action TEXT, payload TEXT,
    PRIMARY KEY(job,revision));
"""


def _now():
    return datetime.now(timezone.utc).isoformat()


def _read(value):
    return json.loads(value) if value else None


@contextmanager
def database(home, write=False):
    path = home / DATABASE
    check(
        path.resolve() == path
        and (not os.path.lexists(path) or (path.is_file() and path.stat().st_nlink == 1)),
        "The movement store must be a local regular file.",
    )
    mode = "rwc" if write else "ro"
    with closing(sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=8)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        if write:
            db.executescript(_SCHEMA)
        with db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db


def _refresh_status(row, home):
    if row["status"] not in ("queued", "running"):
        return row["status"]
    if time.time() - row["updated"] > 300:
        with _DISPATCH:
            # Include the interval between taking the next home off the
            # queue and committing the worker's SQL claim.
            waiting = row["status"] == "queued" and (home in _PENDING or home in _ACTIVE_HOMES)
            if row["attempt"] not in _RUNNING and not waiting:
                return "failed"
    return "running"


def _schedule(home):
    """One pending entry per home, independent of the number and size of its jobs."""
    global _WORKING
    with _DISPATCH:
        _PENDING[home] = None
        if _WORKING < _WORKERS:
            _WORKING += 1
            try:
                threading.Thread(target=_drain, name="tmc-recount", daemon=True).start()
            except RuntimeError:
                _WORKING -= 1
                if not _WORKING:
                    _PENDING.pop(home, None)
                    raise


def _drain():
    global _WORKING
    while True:
        with _DISPATCH:
            if not _PENDING:
                _WORKING -= 1
                return
            home, _ = _PENDING.popitem(last=False)
            _ACTIVE_HOMES[home] += 1
        try:
            with database(home, True) as db:
                # BEGIN IMMEDIATE serializes claims even if several desktop
                # processes have submitted requests to this same archive.
                rows = db.execute(
                    "SELECT id, camera, shift, attempt, spec FROM jobs "
                    "WHERE status='queued' ORDER BY updated,rowid LIMIT 2"
                ).fetchall()
                if not rows:
                    continue
                job, camera, shift, attempt, raw = rows[0]
                db.execute("UPDATE jobs SET status='running', updated=? WHERE id=?", (time.time(), job))
            with _DISPATCH:
                _RUNNING.add(attempt)
                if len(rows) > 1:
                    _PENDING[home] = None
            try:
                _process(home, camera, shift, job, attempt, _read(raw))
            finally:
                with _DISPATCH:
                    _RUNNING.discard(attempt)
        except Exception:
            # Leave an interrupted attempt discoverable and retryable even
            # when the store itself could not be opened to record its error.
            _LOG.exception("TMC queue worker interrupted")
        finally:
            with _DISPATCH:
                _ACTIVE_HOMES[home] -= 1
                if not _ACTIVE_HOMES[home]:
                    del _ACTIVE_HOMES[home]


def _get(db, camera, shift, job, revision=None):
    row = db.execute(
        "SELECT * FROM jobs WHERE id=? AND camera=? AND shift=?", (job, camera, shift)
    ).fetchone()
    check(row, "Unknown recount for this shift.")
    if revision is not None:
        check(row["revision"] == revision, "This draft has changed. Reload it before saving.")
        check(row["status"] == "review", "Only an open completed draft can be edited.")
    return row


def _items(db, job):
    return [
        _read(r[0]) for r in db.execute("SELECT current FROM events WHERE job=? ORDER BY position", (job,))
    ]


def _detail(row, home):
    status = _refresh_status(row, home)
    spec = _read(row["spec"])
    return dict(
        job_id=row["id"],
        status=status,
        queued=status == "running" and row["status"] == "queued",
        revision=row["revision"],
        created=row["created"],
        progress=row["progress"],
        plan=spec["plan"],
        sensitivity=spec["sensitivity"],
        error=row["error"] or ("Recount interrupted. Resubmit the same job." if status == "failed" else None),
        summary=_read(row["summary"]),
        quality=_read(row["quality"]) or {},
        validation=_read(row["validation"]),
        context=_read(row["context"]),
        frozen_digest=row["frozen_digest"],
    )


def inventory(home, camera, shift):
    src = Source(home, camera, shift)
    jobs = []
    plan = None
    if (home / DATABASE).exists():
        with database(home) as db:
            for row in db.execute(
                "SELECT id, status, attempt, updated, revision, created FROM jobs "
                "WHERE camera=? AND shift=? AND source=? ORDER BY created DESC, rowid DESC",
                (camera, shift, src.source_id),
            ):
                status = _refresh_status(row, home)
                jobs.append(
                    dict(
                        job_id=row["id"],
                        status=status,
                        queued=status == "running" and row["status"] == "queued",
                        revision=row["revision"],
                        created=row["created"],
                    )
                )
            if jobs:
                # Gate plans can be large. Fetch only the most recent one.
                spec = db.execute("SELECT spec FROM jobs WHERE id=?", (jobs[0]["job_id"],)).fetchone()
                plan = _read(spec[0])["plan"]
    itc = tmc_itc.metadata(home, camera)
    if not plan and src.original:
        try:
            plan = tmc_itc.recorded_plan(src.original)
            if itc["site"] and itc["site"]["id"] == src.scope.get("site"):
                for gate in plan["gates"]:
                    gate["arm"] = itc["gate_arms"].get(gate["name"], gate["arm"])
        except (TypeError, KeyError, ValueError):
            pass  # Invalid legacy geometry requires a new plan.
    return dict(
        source_id=src.source_id,
        itc=itc,
        clips=src.clips,
        continuous=src.continuous,
        classes=list(field.DETAILED_CLASSES),
        plan=plan,
        jobs=jobs,
    )


def suggestions(home, camera, shift, source_id):
    from .tmc_engine import suggest

    src = Source(home, camera, shift, source_id)
    # Never group equal local IDs across sessions. Use the longest continuous view.
    sid = max(src.durations, key=src.durations.get)
    result = suggest(src.observations(src.by_session[sid], Clock(sid), lambda: None))
    src.recheck()
    return dict(suggestions=result, session_id=sid)


def _process(home, camera, shift, job, attempt, spec):
    from .tmc_reports import summary

    try:
        check(spec["policy"] == POLICY, "Recount policy changed. Start a fresh recount.")
        src = Source(home, camera, shift, spec["source_id"])
        n = 0

        def progress():
            nonlocal n
            n += 1
            with database(home, True) as db:
                check(
                    db.execute(
                        "UPDATE jobs SET progress=?,updated=? WHERE id=? AND attempt=?",
                        (min(98, round(98 * n / len(src.clips))), time.time(), job, attempt),
                    ).rowcount,
                    "Another recount has superseded this attempt.",
                )

        events, quality, ctx = recount(src, spec["plan"], job, spec["sensitivity"], progress)
        ctx.update(
            policy=POLICY,
            plan_id=digest(spec["plan"]),
            profiles=src.scope["profiles"],
            clips=src.clips,
            **lane_policy(spec["plan"]),
        )
        report = summary(spec["plan"], events, ctx)
        src.recheck()
        with database(home, True) as db:
            check(_get(db, camera, shift, job)["attempt"] == attempt, "Obsolete attempt.")
            for position, event in enumerate(events):
                raw = encode(event)
                db.execute(
                    "INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        job,
                        event["id"],
                        position,
                        event["kind"],
                        int(event.get("unstable", False)),
                        event.get("route_id"),
                        event["decision"],
                        raw,
                        raw,
                    ),
                )
            db.execute(
                "UPDATE jobs SET status='review',progress=100,context=?,quality=?,summary=?,updated=? "
                "WHERE id=?",
                (encode(ctx), encode(quality), encode(report), time.time(), job),
            )
    except Exception as exc:
        if not isinstance(exc, NotReady):
            _LOG.exception("TMC recount failed for %s", job)
        message = (
            str(exc)
            if isinstance(exc, NotReady)
            else "Recount failed. Check the archived evidence and storage."
        )
        with database(home, True) as db:
            db.execute(
                "UPDATE jobs SET status='failed',error=?,updated=? WHERE id=? AND attempt=?",
                (message, time.time(), job, attempt),
            )


def submit(home, camera, shift, body):
    from .tmc_engine import validate_plan

    try:
        plan = validate_plan(body["plan"])
    except (ValueError, TypeError, KeyError) as exc:
        raise NotReady("Check the gate layout, routes and calibration. " + str(exc)[:160]) from None
    check(
        type(plan.get("clock_verified", False)) is bool
        and type(plan.get("clock_offset_ms", 0)) is int
        and abs(plan.get("clock_offset_ms", 0)) <= 86_400_000,
        "Invalid clock configuration.",
    )
    spec = dict(
        policy=POLICY,
        source_id=body["source_id"],
        plan=plan,
        sensitivity=body["sensitivity"],
        **lane_policy(plan),
    )
    request_id = body.get("request_id")
    job = digest([camera, shift, str(UUID(request_id)) if request_id else spec])
    return _enqueue(home, camera, shift, job, spec)


def retry(home, camera, shift, job, revision):
    return _enqueue(home, camera, shift, job, None, revision)


def _enqueue(home, camera, shift, job, spec, revision=None):
    attempt = uuid4().hex
    with database(home, True) as db:
        if spec is None:
            row = _get(db, camera, shift, job)
            check(row["revision"] == revision, "The recount changed. Reload it before retrying.")
            check(row["status"] in ("failed", "queued", "running"), "This recount is already complete.")
            old_spec = _read(row["spec"])
            current = dict(old_spec, policy=POLICY, **lane_policy(old_spec["plan"]))
            if old_spec != current:
                # Never publish current-engine evidence under a prior identity.
                check(_refresh_status(row, home) == "failed", "A previous recount is still active.")
                spec = current
                # Share in-flight attempts but never redirect a new request
                # to a completed or signed-off version, even for the same plan.
                while True:
                    job = digest(["retry", camera, shift, job, spec])
                    row = db.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
                    if not row or row["status"] not in ("review", "frozen"):
                        break
        else:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
        if row:
            if spec is not None:
                check(row["spec"] == encode(spec), "This request ID already refers to a different plan.")
            if _refresh_status(row, home) != "failed":
                if row["status"] == "queued":
                    # A duplicate submission may follow a desktop restart,
                    # before the interruption timeout. Resume the saved queue
                    # without replacing this attempt or changing its order.
                    with _DISPATCH:
                        scheduled = home in _PENDING or home in _ACTIVE_HOMES
                    if not scheduled:
                        _schedule(home)
                return _detail(row, home)
            db.execute(
                "UPDATE jobs SET status='queued',progress=0,attempt=?,updated=?,error=NULL WHERE id=?",
                (attempt, time.time(), job),
            )
        else:
            db.execute(
                "INSERT INTO jobs(id,camera,shift,source,created,spec,status,progress,attempt,updated) "
                "VALUES(?,?,?,?,?,?,'queued',0,?,?)",
                (job, camera, shift, spec["source_id"], _now(), encode(spec), attempt, time.time()),
            )
    try:
        _schedule(home)
    except RuntimeError:
        with database(home, True) as db:
            db.execute(
                "UPDATE jobs SET status='failed',error=? WHERE id=? AND attempt=? AND status='queued'",
                ("Could not start a recount worker. Retry this recount.", job, attempt),
            )
        raise
    return dict(job_id=job, status="running", revision=0)


def detail(home, camera, shift, job):
    with database(home) as db:
        row = _get(db, camera, shift, job)
        doc = _detail(row, home)
        if not doc["summary"]:
            return doc
        events = _items(db, job)
        if row["status"] == "frozen":
            seal = _seal(dict(doc, **_audit_rows(db, job)), events)
            check(row["frozen_digest"] == seal, "Draft integrity failed.")
    src = Source(home, camera, shift, row["source"]) if (home / "hsr.json").is_file() else None
    doc["itc"] = tmc_itc.assessment(home, doc, events, src)
    return doc


def page(home, camera, shift, job, cursor, mode, route_id):
    where = "job=?"
    args = [job]
    if mode in ("pending", "accept", "reject"):
        where += " AND decision=?"
        args.append(mode)
    elif mode == "unstable":
        where += " AND unstable=1"
    elif mode == "proposed":
        where += " AND json_extract(current,'$.class_proposal') IS NOT NULL"
    elif mode == "lane_review":
        where += " AND kind='exception' AND json_extract(current,'$.reason')='ambiguous_lane_assignment'"
    elif mode == "recovery":
        where += " AND json_extract(current,'$.recovery.method') IS NOT NULL"
    elif mode == "recovered":
        where += " AND json_extract(current,'$.recovered') IS NOT NULL"
    elif mode == "unknown":
        where += """ AND (decision='accept' OR (kind='movement' AND decision='pending'))
                     AND json_extract(current,'$.vehicle_class')='UNKNOWN'"""
    elif mode in ("movement", "exception"):
        where += " AND kind=?"
        args.append(mode)
    if route_id:
        where += " AND route=?"
        args.append(route_id)
    with database(home) as db:
        row = _get(db, camera, shift, job)
        total = db.execute("SELECT count(*) FROM events WHERE " + where, args).fetchone()[0]
        items = [
            _read(r[0])
            for r in db.execute(
                "SELECT current FROM events WHERE " + where + " ORDER BY position LIMIT 50 OFFSET ?",
                [*args, cursor],
            )
        ]
    return dict(
        items=items,
        total=total,
        next_cursor=cursor + 50 if total > cursor + 50 else None,
        revision=row["revision"],
    )


def _track_ids(event):
    # A reviewed split trajectory uses both observations. Track zero is a
    # manually entered journey with no associated tracker identity.
    ids = {event["track_id"]} if event["track_id"] else set()
    exit_id = (event.get("recovery") or {}).get("exit_track_id")
    if exit_id:
        ids.add(exit_id)
    return ids


def _companion(entry, other):
    proposal = entry.get("recovery") or {}
    return (proposal.get("exit_track_id"), proposal.get("exit_ordinal")) == (
        other["track_id"],
        other["ordinal"],
    )


def _decide(db, row, ctx, plan, body, src, reviewer):
    raw = db.execute(
        "SELECT original FROM events WHERE job=? AND id=?", (row["id"], body["event_id"])
    ).fetchone()
    check(raw, "Unknown event.")
    # Always apply a complete replacement to the immutable machine event, including undo.
    event = _read(raw[0])
    decision = body["decision"]
    note = body["note"].strip()
    check(note or decision == "pending", "Give a reason for this decision.")
    if decision == "accept":
        label = body.get("vehicle_class") or event["vehicle_class"]
        check(label in field.DETAILED_CLASSES, "Select an ITC class.")
        if label in ("VAN", "OTHER"):
            try:
                field.validate_evidence(label, note)
            except ValueError as exc:
                raise NotReady(str(exc)) from None
        key = body.get("route_id") or event["route_id"]
        route = next((r for r in plan["routes"] if r["id"] == key), None)
        check(route and not route.get("blind"), "Select a permitted, visible movement.")
        event.update(
            route_id=key, origin=route["origin"], destination=route["destination"], vehicle_class=label
        )
        sid = event["session_id"]
        if event["kind"] == "exception":
            check(
                all(body.get(side + "_us") is not None for side in ("entry", "exit")),
                "A manual movement requires two verified times.",
            )
        for side in ("entry", "exit"):
            us = body.get(side + "_us")
            if us is None or (us == event.get(side + "_us") and event["kind"] == "movement"):
                continue
            before, after = src.manual_anchors(sid, us)
            # These measurements refer to the machine bracket only. The
            # immutable original retains them when a reviewer moves a time.
            event.pop(side + "_box", None)
            event.pop(side + "_crossing", None)
            event[side + "_before"], _, event[side + "_before_clip"] = before
            event[side + "_frame"], _, event[side + "_clip"] = after
            event[side + "_time"] = stamp(ctx["session_starts"][sid], us)
            event[side + "_us"] = us
    if decision == "accept" or (decision == "pending" and event["kind"] == "movement"):
        key, sid = event["route_id"], event["session_id"]
        start, end = event["entry_us"], event["exit_us"]
        check(
            0 <= start < end <= src.durations[sid] and end - start <= plan["max_travel_seconds"] * 1e6,
            "Check ordering, duration and the recording bounds.",
        )
        for prior in _items(db, row["id"]):
            if (
                prior["id"] == event["id"]
                or prior["session_id"] != sid
                or prior["decision"] == "reject"
                or (prior["kind"] != "movement" and prior["decision"] != "accept")
            ):
                continue
            check(
                not (_companion(event, prior) or _companion(prior, event)),
                "The other end of this recovery has already been accepted. Review that decision first.",
            )
            overlap = start < prior["exit_us"] and end > prior["entry_us"]
            check(
                not (overlap and _track_ids(event).intersection(_track_ids(prior)))
                and not (
                    key == prior["route_id"]
                    and start == prior["entry_us"]
                    and end == prior["exit_us"]
                    and "exception" in (event["kind"], prior["kind"])
                ),
                "Resolve the overlapping movement before accepting.",
            )
    event.update(decision=decision, note=note, reviewer=reviewer)
    db.execute(
        "UPDATE events SET decision=?,current=?,route=? WHERE job=? AND id=?",
        (decision, encode(event), event.get("route_id"), row["id"], event["id"]),
    )


def _new_journey(db, job, src, body):
    sid = body["session_id"]
    check(sid in src.origins, "Choose a session in this shift.")
    event_id = digest([job, "manual", body["revision"]])
    # Zero is reserved for manual journeys. It is never a tracker identity.
    event = dict(
        id=event_id,
        session_id=sid,
        track_id=0,
        kind="exception",
        reason="manual_addition",
        path=[],
        ordinal=body["revision"] + 1,
        unstable=False,
        vehicle_class="UNKNOWN",
        route_id=None,
        origin=None,
        destination=None,
        decision="pending",
        note="",
        reviewer=None,
    )
    for side in ("entry", "exit"):
        for suffix in ("_before", "_frame", "_before_clip", "_clip", "_us", "_time"):
            event[side + suffix] = None
    position = db.execute("SELECT count(*) FROM events WHERE job=?", (job,)).fetchone()[0]
    raw = encode(event)
    db.execute(
        "INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?)",
        (job, event_id, position, "exception", 0, None, "pending", raw, raw),
    )
    return dict(body, event_id=event_id, decision="accept")


def _audit_rows(db, job):
    history = [
        dict(dict(r), payload=_read(r["payload"]))
        for r in db.execute("SELECT * FROM history WHERE job=? ORDER BY revision", (job,))
    ]
    # A reopened draft has its own complete audit snapshot. Retain the actual
    # job attribution of each earlier revision, including across generations.
    origin = job
    for item in reversed(history):
        item["job"] = origin
        if item["action"] == "reopen":
            origin = item["payload"]["job_id"]
    return dict(
        original=[
            _read(r[0])
            for r in db.execute("SELECT original FROM events WHERE job=? ORDER BY position", (job,))
        ],
        history=history,
    )


def _seal(doc, events):
    return digest(
        [
            doc[key]
            for key in (
                "job_id",
                "created",
                "context",
                "plan",
                "sensitivity",
                "quality",
                "summary",
                "validation",
                "original",
                "history",
                "revision",
            )
        ]
        + [events]
    )


def reopen(home, camera, shift, job, body, reviewer):
    """Branch a verified frozen draft with its decisions and manual evidence."""
    from .tmc_reports import summary

    rev = body["revision"]
    request_id = body.get("request_id")
    key = str(UUID(request_id)) if request_id else uuid4().hex
    child = digest(["reopen", camera, shift, job, rev, key])
    with database(home) as db:
        prior = _get(db, camera, shift, job)
        check(prior["status"] == "frozen", "Choose a frozen recount to reopen.")
        check(prior["revision"] == rev, "The selected revision changed. Reload the recount.")
    source = Source(home, camera, shift, prior["source"])
    source.recheck(media=True)
    with database(home, True) as db:
        row = _get(db, camera, shift, job)
        check(
            row["status"] == "frozen" and row["revision"] == rev and row["source"] == prior["source"],
            "The selected revision changed. Reload the recount.",
        )
        doc = _detail(row, home)
        events = _items(db, job)
        check(
            doc["context"]["source_id"] == row["source"]
            and row["frozen_digest"] == _seal(dict(doc, **_audit_rows(db, job)), events),
            "Draft integrity failed.",
        )
        parent = dict(job_id=job, revision=rev, frozen_digest=row["frozen_digest"])
        previous = db.execute("SELECT * FROM jobs WHERE id=?", (child,)).fetchone()
        if previous:
            check(_read(previous["context"]).get("reopened_from") == parent, "Reopen request mismatch.")
            return dict(job_id=child, revision=previous["revision"], status=previous["status"])

        ctx = doc["context"]
        ctx.pop("itc_binding", None)
        ctx.update(job_id=child, revision=rev + 1, frozen=False, validation=None, reopened_from=parent)
        report = summary(doc["plan"], events, ctx)
        created = _now()
        db.execute(
            "INSERT INTO jobs(id,camera,shift,source,created,spec,status,progress,updated,"
            "revision,context,quality,summary) VALUES(?,?,?,?,?,?,'review',100,?,?,?,?,?)",
            (
                child,
                camera,
                shift,
                row["source"],
                created,
                row["spec"],
                time.time(),
                rev + 1,
                encode(ctx),
                row["quality"],
                encode(report),
            ),
        )
        # Event IDs are scoped by job, so prior decisions and their references
        # remain meaningful while edits in this copy cannot affect the parent.
        db.execute(
            "INSERT INTO events SELECT ?,id,position,kind,unstable,route,decision,original,current "
            "FROM events WHERE job=?",
            (child, job),
        )
        db.execute(
            "INSERT INTO history SELECT ?,revision,saved,reviewer,action,payload FROM history WHERE job=?",
            (child, job),
        )
        db.execute(
            "INSERT INTO history VALUES(?,?,?,?,?,?)",
            (child, rev + 1, created, reviewer, "reopen", encode(parent)),
        )
    return dict(job_id=child, revision=rev + 1, status="review")


def update(home, camera, shift, job, action, body, reviewer):
    from . import tmc_reports

    rev = body["revision"]
    with database(home) as db:
        prior = _get(db, camera, shift, job, rev)
    src = Source(home, camera, shift, prior["source"])
    if action == "freeze":
        src.recheck(media=True)
    with database(home, True) as db:
        row = _get(db, camera, shift, job, rev)
        plan = _read(row["spec"])["plan"]
        ctx = _read(row["context"])
        ctx["revision"] = rev + 1
        validation = _read(row["validation"])
        if action == "manual":
            body = _new_journey(db, job, src, body)
        if action in ("manual", "decisions"):
            _decide(db, row, ctx, plan, body, src, reviewer)
            if action == "manual":
                # Preserve the first manual evidence and brackets even on later rejection.
                db.execute("UPDATE events SET original=current WHERE job=? AND id=?", (job, body["event_id"]))
            validation = None
        events = _items(db, job)
        if action == "validate":
            check(body["fully_reviewed"], "Confirm independent coverage of the complete recording.")
            try:
                validation = tmc_reports.score(plan, events, ctx, body["reference"], body["tolerance_ms"])
            except (ValueError, TypeError, KeyError) as exc:
                raise NotReady("Check reference data. " + str(exc)[:160]) from None
        ctx["frozen"] = action == "freeze"
        ctx["validation"] = validation
        summary = tmc_reports.summary(plan, events, ctx)
        if ctx["frozen"]:
            draft = dict(_detail(row, home), context=ctx, summary=summary)
            ctx["itc_binding"] = tmc_itc.assessment(home, draft, events, src)["binding"]
        db.execute(
            "INSERT INTO history VALUES(?,?,?,?,?,?)", (job, rev + 1, _now(), reviewer, action, encode(body))
        )
        state = "frozen" if ctx["frozen"] else "review"
        db.execute(
            "UPDATE jobs SET revision=?,context=?,summary=?,status=?,validation=? WHERE id=?",
            (rev + 1, encode(ctx), encode(summary), state, encode(validation), job),
        )
        if ctx["frozen"]:
            doc = dict(_detail(_get(db, camera, shift, job), home), **_audit_rows(db, job))
            db.execute("UPDATE jobs SET frozen_digest=? WHERE id=?", (_seal(doc, events), job))
        return dict(revision=rev + 1, validation=validation)


def download(home, camera, shift, job, ledger):
    from . import tmc_reports

    with database(home) as db:
        row = _get(db, camera, shift, job)
        check(row["status"] in ("review", "frozen"), "Finish this recount first.")
        doc = _detail(row, home)
        events = _items(db, job)
        if ledger or row["status"] == "frozen":
            doc.update(_audit_rows(db, job))
    src = Source(home, camera, shift, row["source"])
    src.recheck(media=True)
    if row["status"] == "frozen":
        check(row["frozen_digest"] == _seal(doc, events), "Draft integrity failed.")
    doc["itc"] = tmc_itc.assessment(home, doc, events, src)
    payload = (
        encode(dict(doc, events=events)).encode()
        if ledger
        else tmc_reports.workbook(doc["plan"], events, dict(doc["context"], itc=doc["itc"]))
    )
    with database(home) as db:
        check(_get(db, camera, shift, job)["revision"] == row["revision"], "Draft changed during export.")
    check(tmc_itc.assessment(home, doc, events, src) == doc["itc"], "Project changed during export.")
    return payload
