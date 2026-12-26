"""Scoped field evidence and human adjudications. No writes to the capture catalog."""

from __future__ import annotations

import csv
from collections import Counter
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time
from uuid import UUID
import zipfile

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from study_classification.itc import (
    DETAIL_FIELDS, DETAILED_CLASSES, ReviewClass, detail, validate_detail, validate_evidence,
)

from . import field_media_archive as archive
from .field_workload import protected_export
from .field_profile import OVERHEAD_PROFILES
from .field_store import FieldStore, load_config, camera_identity

CLASSES = ("LV", "MV", "HV", "MC", "3W", "UNKNOWN")
DIRECTIONS = ("positive_to_negative", "negative_to_positive")
DUBAI = timezone(timedelta(hours=4))
LEGACY = "legacy"
PAGE = 12


class NotReady(ValueError):
    """Safe message for an operator. Never include paths, URLs or SQL errors."""


def _json(value):
    return json.dumps(value, separators=(",", ":"), allow_nan=False)


def _utc(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("Missing UTC offset")
    return parsed.astimezone(timezone.utc)


def _string(value):
    # Neutralize spreadsheet formulas for all fields including operator-declared names.
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def _origin(epoch):
    return "backfill" if UUID(epoch).version == 5 else "live"


def provisional(home, cid):
    """Detach the SQLite cursor before a slow or abandoned client receives any bytes."""
    data = tempfile.TemporaryFile(mode="w+b", dir=home)
    try:
        deadline = time.monotonic() + 90
        with closing(FieldStore(home).evidence(cid)) as rows:
            for line in rows:
                if time.monotonic() > deadline:
                    raise NotReady("Evidence preparation exceeded 90 seconds. Try a closed shift instead.")
                data.write(line.encode("utf-8"))
        data.seek(0)
        return data
    except BaseException:
        data.close()
        raise


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    shift_id: str = Field(min_length=1, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")
    session_id: str = Field(min_length=1, max_length=100, pattern=r"^[a-zA-Z0-9_-]+$")
    track_id: int = Field(gt=0, le=2**63 - 1)
    revision: int = Field(ge=0, le=2**31 - 1)
    label: ReviewClass
    reviewer: str = Field(min_length=1, max_length=60, pattern=r"^[^@\r\n\t/\\:]+$")
    reviewer_evidence: str | None = Field(default=None, max_length=160)

    @model_validator(mode="after")
    def supporting_evidence(self):
        self.reviewer_evidence = validate_evidence(self.label, self.reviewer_evidence)
        return self

    @field_validator("reviewer")
    @classmethod
    def identify(cls, v):
        if not v.strip():
            raise ValueError("Enter a reviewer name")
        return v.strip()


@contextmanager
def _reviews(home, *, create=False):
    path = home / "reviews.sqlite3"
    for ext in ("", "-wal", "-shm", "-journal"):
        side = path.with_name(path.name + ext)
        if side.resolve() != side or side.is_symlink() or (side.exists() and side.stat().st_nlink != 1):
            raise ValueError("Invalid review path")
    if not path.exists() and not create:
        yield None
        return
    with closing(
        sqlite3.connect(path.as_uri() + ("?mode=rwc" if create else "?mode=ro"), uri=True, timeout=4)
    ) as db:
        db.row_factory = sqlite3.Row
        if create:
            db.execute("""CREATE TABLE IF NOT EXISTS decisions(
                camera TEXT, shift TEXT, session TEXT, track INTEGER, revision INTEGER,
                label TEXT NOT NULL, reviewer TEXT NOT NULL, saved TEXT NOT NULL, source TEXT NOT NULL,
                PRIMARY KEY(camera,shift,session,track,revision))""")
        yield db


def _scope(row):
    return row["shift_id"] if "shift_id" in row.keys() and row["shift_id"] else LEGACY


def shifts(home, cid):
    """Expose the full list of locally registered shifts without any source credentials."""
    with FieldStore(home).db() as db:
        cols = {r[1] for r in db.execute("PRAGMA table_info(segments)")}
        scope = "coalesce(shift_id,'legacy')" if "shift_id" in cols else "'legacy'"
        items = [
            dict(r)
            for r in db.execute(
                f"""SELECT {scope} AS shift_id,min(started) AS start_utc,
            max(started) AS last_segment_utc,count(*) AS segments,sum(state!='done') AS incomplete
            FROM segments WHERE camera=? GROUP BY 1 ORDER BY last_segment_utc DESC""",
                (cid,),
            )
        ]
    return items


def _check_idle(db, cid):
    control = db.execute("SELECT until,snapshot FROM controls WHERE camera=?", (cid,)).fetchone()
    if not control:
        raise NotReady("Camera is unavailable.")
    snapshot = json.loads(control["snapshot"] or "{}")
    if (
        control["until"] > time.time()
        or snapshot.get("desired_running")
        or snapshot.get("state") in ("starting", "recording", "stopping", "reconnecting")
    ):
        raise NotReady("Stop this camera and wait for the last segment before closing a shift.")


def _seed(table):
    table.executescript("""
        CREATE TABLE media(epoch TEXT,seq INTEGER,sha TEXT,started TEXT,duration REAL,origin TEXT,
            session TEXT,offset_frames INTEGER,frames INTEGER,discontinuity TEXT,session_break TEXT,
            PRIMARY KEY(epoch,seq));
        CREATE UNIQUE INDEX session_head ON media(session) WHERE offset_frames=0;
        CREATE TABLE tracks(session TEXT,tid INTEGER,first_frame INTEGER,last_frame INTEGER,
            auto TEXT,reason TEXT,conflict INTEGER,support INTEGER,frame TEXT,epoch TEXT,seq INTEGER,
            revision INTEGER DEFAULT 0,manual TEXT,reviewer TEXT,movements INTEGER DEFAULT 0,
            repeat_crossing INTEGER DEFAULT 0,itc_auto TEXT,native_label TEXT,itc_reason TEXT,native_votes TEXT,
            reviewer_evidence TEXT,PRIMARY KEY(session,tid));
        CREATE TABLE vote_detail(session TEXT,tid INTEGER,detail TEXT,hint TEXT,kind TEXT,observations INTEGER,
            PRIMARY KEY(session,tid));
        CREATE TABLE events(session TEXT,tid INTEGER,ordinal INTEGER,utc TEXT,direction TEXT,
            epoch TEXT,seq INTEGER,PRIMARY KEY(session,tid,ordinal));
        CREATE TABLE revisions(session TEXT,tid INTEGER,revision INTEGER,label TEXT,reviewer TEXT,saved TEXT,
            reviewer_evidence TEXT);
        CREATE INDEX by_track ON events(session,tid);
    """)


def _vote_detail(value):
    """Accept only bounded numeric diagnostics, never display raw worker fields."""
    names = ("primary", "extra", "unmatched", "unmapped", "weak", "strong",
             "family_conflicts", "supplemental_conflicts")
    if not isinstance(value, dict):
        return None
    if not all(type(value.get(k)) is int and 0 <= value[k] <= 2**31 - 1 for k in names):
        return None
    total = value["primary"] + value["extra"]
    if (sum(value[k] for k in names[2:6]) != total or value["family_conflicts"] > total
            or value["supplemental_conflicts"] > total):
        return None
    return {key: value[key] for key in names}


def _tracking_type(track, result):
    """The tracker merges some visually similar types. Keep these distinct from survey decisions."""
    views = track.get("observed_frames")
    kind = track.get("label")
    if (track["study_class"] != "UNKNOWN" or track.get("label_consistent") is not True
            or kind not in ("car", "motorcycle", "bus", "truck") or type(views) is not int
            or not 3 <= views <= track["last_frame"] - track["first_frame"] + 1 <= result["session_frames"]):
        return None, None
    if kind == "car":
        kind = "car or van"
    return kind, views


def _review_hint(track, result, detail):
    """Allow a bounded, attributed tracking observation only in unresolved review."""
    hint = track.get("review_hint")
    if not isinstance(hint, dict) or track.get("study_class") != "UNKNOWN" or track.get("supporting_views"):
        return None
    from vision.field_overhead import DIGEST

    profile = result.get("profile")
    if (not isinstance(profile, dict) or profile.get("scene_profile") not in OVERHEAD_PROFILES
            or result.get("detector_sha256") != DIGEST or hint.get("source") != "visdrone"
            or hint.get("category") not in ("car", "van", "truck", "bus", "motorcycle")):
        return None
    if "uvh_evidence" in track and (detail is None or detail["unmatched"] != detail["primary"] + detail["extra"]
                                   or detail["family_conflicts"] or detail["supplemental_conflicts"]):
        return None
    keys = ("views", "first_frame", "last_frame", "span_us")
    if not all(type(hint.get(k)) is int and 0 < hint[k] < 2**53 for k in keys):
        return None
    score = hint.get("min_confidence")
    if (type(score) not in (float, int) or not 0.65 <= score <= 1
            or not track["first_frame"] <= hint["first_frame"] < hint["last_frame"] <= track["last_frame"] <= result["session_frames"]
            or not 3 <= hint["views"] <= hint["last_frame"] - hint["first_frame"] + 1
            or hint["span_us"] < max(500_000, 200_000 * (hint["views"] - 1))):
        return None
    return {key: hint[key] for key in (*keys, "source", "category", "min_confidence")}


def _add_result(table, row, result):
    sid = result["session_id"]
    start = result.get("session_started_at") or row["started"]
    first = _utc(start)
    offset = result["session_frames"] - result["frames"]
    if offset:
        prior = table.execute(
            "SELECT session,started,offset_frames+frames FROM media WHERE epoch=? AND seq=?",
            (row["epoch"], row["seq"] - 1),
        ).fetchone()
        if not prior or prior[0] != sid or prior[2] != offset:
            raise NotReady("A tracker session is incomplete. Check the archive before export.")
        anchor = _utc(
            table.execute("SELECT started FROM media WHERE session=? AND offset_frames=0", (sid,)).fetchone()[
                0
            ]
        )
        if result.get("session_started_at") and abs((first - anchor).total_seconds()) > 0.001:
            raise NotReady("A session clock changed mid-track. Verify segment timing.")
        first = anchor
    elif abs((first - _utc(row["started"])).total_seconds()) > 0.001:
        raise NotReady("A session clock differs from its first segment.")
    if (
        result["camera_id"] != row["camera"]
        or row["seq"] != result["sequence"]
        or row["epoch"] != result["epoch"]
        or offset < 0
        or result["frames"] <= 0
    ):
        raise ValueError("Invalid segment identity")
    table.execute(
        "INSERT INTO media VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (
            row["epoch"],
            row["seq"],
            row["sha"],
            row["started"],
            row["seconds"],
            _origin(row["epoch"]),
            sid,
            offset,
            result["frames"],
            row["discontinuity"] if "discontinuity" in row.keys() else None,
            result.get("session_break"),
        ),
    )
    candidates = {item["track_id"]: item for item in result.get("review_candidates", [])}
    for track in result["tracks_detail"]:
        tid = track["track_id"]
        if track["study_class"] not in CLASSES:
            raise ValueError("Invalid vehicle class")
        # The same track can be revised by later segments. Keep only its latest
        # unresolved observations in this disposable snapshot.
        diagnostics = _vote_detail(track.get("uvh_evidence")) if track["study_class"] == "UNKNOWN" else None
        hint = _review_hint(track, result, diagnostics)
        kind, observations = _tracking_type(track, result)
        if diagnostics is not None or hint is not None or kind:
            table.execute("INSERT OR REPLACE INTO vote_detail VALUES(?,?,?,?,?,?)",
                          (sid, tid, _json(diagnostics) if diagnostics else None, _json(hint) if hint else None,
                           kind, observations))
        elif offset:
            table.execute("DELETE FROM vote_detail WHERE session=? AND tid=?", (sid, tid))
        if any(k in track for k in DETAIL_FIELDS):
            vehicle = validate_detail(track, track["study_class"], track["supporting_views"])
        else:
            # A legacy broad total has no independent body-type evidence.
            vehicle = detail(track["study_class"], track["supporting_views"], {})
        candidate = candidates.get(tid, {})
        frames = candidate.get("frames", [])
        best = next((f for f in frames if offset < f["frame_id"] <= result["session_frames"]), None)
        if (
            best is None
            and track.get("last_box")
            and offset < track["last_frame"] <= result["session_frames"]
        ):
            previous = table.execute(
                "SELECT frame FROM tracks WHERE session=? AND tid=?", (sid, tid)
            ).fetchone()
            if not previous or not previous["frame"]:
                best = dict(frame_id=track["last_frame"], box=track["last_box"])
        conflict = (bool(candidate.get("conflict")) or "conflict" in track["reason"].lower()
                    or vehicle["itc_reason"] == "conflicting_native_classes")
        table.execute(
            """INSERT INTO tracks(session,tid,first_frame,last_frame,auto,reason,conflict,support,frame,epoch,seq,
                    itc_auto,native_label,itc_reason,native_votes)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(session,tid) DO UPDATE SET
            last_frame=excluded.last_frame,auto=excluded.auto,reason=excluded.reason,
            itc_auto=excluded.itc_auto,native_label=excluded.native_label,itc_reason=excluded.itc_reason,
            native_votes=excluded.native_votes,
            conflict=max(tracks.conflict,excluded.conflict),support=excluded.support,
            frame=coalesce(excluded.frame,tracks.frame),
            epoch=CASE WHEN excluded.frame IS NULL AND tracks.frame IS NOT NULL THEN tracks.epoch ELSE excluded.epoch END,
            seq=CASE WHEN excluded.frame IS NULL AND tracks.frame IS NOT NULL THEN tracks.seq ELSE excluded.seq END""",
            (
                sid,
                tid,
                track["first_frame"],
                track["last_frame"],
                track["study_class"],
                track["reason"],
                int(conflict),
                track["supporting_views"],
                _json(best) if best else None,
                row["epoch"],
                row["seq"],
                *(vehicle[k] for k in DETAIL_FIELDS),
            ),
        )
    for movement in result.get("movements", []):
        if not table.execute(
            "UPDATE tracks SET movements=movements+1 WHERE session=? AND tid=?", (sid, movement["track_id"])
        ).rowcount:
            raise NotReady("Missing source track for a survey movement.")
    for event in result["events"]:
        if event["direction"] not in DIRECTIONS or event["elapsed_us"] < 0:
            raise ValueError("Unknown event direction or time")
        at = first + timedelta(microseconds=event["elapsed_us"])
        # Derive this advisory from canonical events in the temporary snapshot.
        # Older shifts do not have per-segment review flags. A real return trip
        # and a potential duplicate both remain in the count pending inspection.
        if event["crossing_index"] > 1:
            table.execute("UPDATE tracks SET repeat_crossing=1 WHERE session=? AND tid=?",
                          (sid, event["track_id"]))
        table.execute(
            "INSERT INTO events VALUES(?,?,?,?,?,?,?)",
            (
                sid,
                event["track_id"],
                event["crossing_index"],
                at.isoformat(),
                event["direction"],
                row["epoch"],
                row["seq"],
            ),
        )


def _import_labels(table, home, cid, shift):
    with _reviews(home) as labels:
        if not labels:
            return
        for row in labels.execute(
            """SELECT * FROM decisions WHERE camera=? AND shift=? ORDER BY revision""", (cid, shift)
        ):
            key = (row["session"], row["track"])
            bound = table.execute(
                """SELECT sha,revision FROM tracks JOIN media USING(epoch,seq)
                    WHERE tracks.session=? AND tid=?""",
                key,
            ).fetchone()
            if not bound or bound[0] != row["source"]:
                raise NotReady("A review no longer matches its source segment. Reconcile the archive first.")
            if row["revision"] != bound["revision"] + 1:
                raise NotReady("Review history is incomplete. Reconcile the archive first.")
            evidence = validate_evidence(
                row["label"], row["reviewer_evidence"] if "reviewer_evidence" in row.keys() else None
            )
            table.execute(
                "INSERT INTO revisions VALUES(?,?,?,?,?,?,?)",
                (*key, row["revision"], row["label"], row["reviewer"], row["saved"], evidence),
            )
            table.execute(
                "UPDATE tracks SET manual=?,reviewer=?,revision=?,reviewer_evidence=? WHERE session=? AND tid=?",
                (row["label"], row["reviewer"], row["revision"], evidence, *key),
            )


@contextmanager
def frozen(home, cid, shift):
    config = load_config(home)
    store = FieldStore(home)
    profiles = {}
    sessions = {}
    start = end = None
    geometry = None
    with closing(sqlite3.connect("")) as table:
        table.row_factory = sqlite3.Row
        _seed(table)
        # Each bounded extraction closes before human input or network I/O.
        with store.db() as db:
            db.execute("BEGIN")
            _check_idle(db, cid)
            service = db.execute("SELECT config,updated FROM service WHERE id=1").fetchone()
            if not service or not config.matches_catalog(service["config"], offline=service["updated"] == 0):
                raise NotReady("Configuration changed. Restart the field service.")
            cols = {r[1] for r in db.execute("PRAGMA table_info(segments)")}
            scope = "coalesce(shift_id,'legacy')" if "shift_id" in cols else "'legacy'"
            order = "coalesce(archive_id,id),id" if "archive_id" in cols else "id"
            rows = db.execute(
                f"""SELECT * FROM segments WHERE camera=? AND {scope}=? ORDER BY {order}""", (cid, shift)
            )
            deadline = time.monotonic() + 90
            for row in rows:
                if row["state"] != "done" or not row["result"]:
                    raise NotReady("Finish analysis and resolve failed segments before closing this shift.")
                if time.monotonic() > deadline:
                    raise NotReady(
                        "Shift preparation exceeded 90 seconds. Retry after other workloads finish."
                    )
                result = json.loads(row["result"])
                _add_result(table, row, result)
                left = _utc(row["started"])
                right = left + timedelta(seconds=row["seconds"])
                start = min(start or left, left)
                end = max(end or right, right)
                if geometry is not None and geometry != row["line"]:
                    raise ValueError("Mixed line geometry")
                geometry = row["line"]
                profile = {
                    k: result.get(k)
                    for k in (
                        "profile",
                        "worker_id",
                        "policy_id",
                        "policy_sha256",
                        "model_sha256",
                        "detector_sha256",
                        "software_sha256",
                    )
                }
                profiles[_json(profile)] = profile
                sessions[result["session_id"]] = (result["tracks"], result["crossings"], result["counts"])
        if start is None:
            raise NotReady("No segments exist for this shift.")
        totals = Counter()
        for tracks, crossings, counts in sessions.values():
            if tracks != sum(counts.values()):
                raise ValueError("Inconsistent track counts")
            totals.update(counts)
        actual = Counter(dict(table.execute("SELECT auto,count(*) FROM tracks GROUP BY auto")))
        expected_events = sum((x[1] or 0) for x in sessions.values())
        actual_events = table.execute(
            "SELECT count(*) FROM events JOIN tracks USING(session,tid)"
        ).fetchone()[0]
        if (
            actual != totals
            or expected_events != actual_events
            or table.execute("SELECT count(*) FROM events").fetchone()[0] != actual_events
        ):
            raise NotReady("Session totals do not reconcile with track and event evidence.")
        _import_labels(table, home, cid, shift)
        spec = next((c for c in config.cameras if c.camera_id == cid), None)
        if spec is None:
            raise NotReady("Selected camera is unavailable.")
        yield (
            table,
            dict(
                camera_id=cid,
                shift_id=shift,
                camera_name=spec.name,
                site=spec.site,
                camera_identity=camera_identity(spec),
                start_utc=start.isoformat(),
                end_utc=end.isoformat(),
                line=json.loads(geometry),
                sessions=len(sessions),
                profiles=list(profiles.values()),
                tracks=sum(actual.values()),
                events=actual_events,
                automatic_classes=dict(actual),
            ),
        )


REVIEW_ELIGIBLE = """(t.auto='UNKNOWN' OR t.conflict=1 OR t.movements>0 OR EXISTS(
    SELECT 1 FROM events x WHERE x.session=t.session AND x.tid=t.tid))"""
ITC_AUTO = "CASE WHEN conflict=1 THEN 'UNKNOWN' ELSE itc_auto END"
ITC_EFFECTIVE = f"""CASE WHEN manual IN ('LV','MV','HV','3W') THEN 'UNKNOWN' ELSE coalesce(manual,{ITC_AUTO}) END"""
_REVIEW_SQL = f"""SELECT t.session AS session_id,t.tid AS track_id,t.reason,t.support,t.auto AS automatic,
    t.itc_auto,t.native_label,t.itc_reason,t.native_votes,t.reviewer_evidence,{ITC_EFFECTIVE} AS itc_class,
    t.revision,t.manual,t.reviewer,t.conflict,t.movements,t.repeat_crossing,t.frame,t.last_frame,t.epoch,t.seq,m.started,m.sha,m.origin,
    m.offset_frames,m.frames,(SELECT count(*) FROM events e WHERE e.session=t.session AND e.tid=t.tid) AS crossings
    FROM tracks t JOIN media m ON m.epoch=t.epoch AND m.seq=t.seq
    WHERE {REVIEW_ELIGIBLE}"""


def _candidate(row):
    if not row:
        raise NotReady("The requested track is no longer in the review queue.")
    item = dict(row)
    frame = json.loads(item["frame"]) if item["frame"] else None
    item["frame"] = frame
    item["frame_index"] = (frame["frame_id"] if frame else item["last_frame"]) - item["offset_frames"] - 1
    return item


def review_page(home, cid, shift, cursor):
    with frozen(home, cid, shift) as (table, scope):
        rows = table.execute(
            _REVIEW_SQL
            + """ ORDER BY t.movements>0 DESC,t.auto='UNKNOWN' DESC,crossings>0 DESC,t.conflict DESC,
                        t.session,t.tid LIMIT ? OFFSET ?""",
            (PAGE + 1, cursor),
        ).fetchall()
        count = table.execute(
            f"SELECT count(*) FROM tracks t WHERE {REVIEW_ELIGIBLE}"
        ).fetchone()[0]
        revised = table.execute("SELECT count(*) FROM tracks WHERE revision>0").fetchone()[0]
        totals = dict(
            table.execute("""SELECT coalesce(manual,auto) AS final,count(*) FROM tracks GROUP BY 1""")
        )
        crossings = dict(
            table.execute("""SELECT coalesce(manual,auto),count(*) FROM events
            JOIN tracks USING(session,tid) GROUP BY 1""")
        )
        detailed = dict(table.execute(f"""SELECT {ITC_EFFECTIVE},count(*) FROM events
            JOIN tracks USING(session,tid) GROUP BY 1"""))
        return dict(
            scope=scope,
            total=count,
            reviewed=revised,
            track_classes=totals,
            crossing_classes=crossings,
            itc_crossing_classes=detailed,
            items=[_candidate(r) for r in rows[:PAGE]],
            next_cursor=cursor + PAGE if len(rows) > PAGE else None,
        )


def save_label(home, cid, decision):
    with frozen(home, cid, decision.shift_id) as (table, _):
        item = _candidate(
            table.execute(
                _REVIEW_SQL + " AND t.session=? AND t.tid=?", (decision.session_id, decision.track_id)
            ).fetchone()
        )
        key = (cid, decision.shift_id, decision.session_id, decision.track_id)
        with _reviews(home, create=True) as db, db:
            db.execute("BEGIN IMMEDIATE")
            revision = db.execute(
                """SELECT coalesce(max(revision),0) FROM decisions
                WHERE camera=? AND shift=? AND session=? AND track=?""",
                key,
            ).fetchone()[0]
            if revision != decision.revision:
                raise NotReady("Another review changed this track. Refresh to see the latest decision.")
            # Upgrade the review ledger on the first successful write only,
            # while holding the same write lock that guards revision numbers.
            if "reviewer_evidence" not in {r[1] for r in db.execute("PRAGMA table_info(decisions)")}:
                db.execute("ALTER TABLE decisions ADD COLUMN reviewer_evidence TEXT")
            db.execute(
                """INSERT INTO decisions(camera,shift,session,track,revision,label,reviewer,saved,source,reviewer_evidence)
                    VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (*key, revision + 1, decision.label, decision.reviewer, archive.utc(), item["sha"],
                 decision.reviewer_evidence),
            )
    return dict(revision=revision + 1, label=decision.label)


def review_frame(home, cid, shift, session, tid):
    with frozen(home, cid, shift) as (table, _):
        item = _candidate(
            table.execute(_REVIEW_SQL + " AND t.session=? AND t.tid=?", (session, tid)).fetchone()
        )
    directory = load_config(home).archive_root(home) / cid
    path = archive._folder(directory, item["epoch"]) / archive._name(item["seq"])
    archive._regular(path)
    with path.open("rb") as handle:
        if hashlib.file_digest(handle, "sha256").hexdigest() != item["sha"]:
            raise NotReady("The stored segment changed. Review image unavailable.")
    index = item["frame_index"]
    if not 0 <= index < item["frames"]:
        raise ValueError("Missing frame")
    filters = [f"select=eq(n\\,{index})", "scale=960:-2"]
    if item["frame"]:
        x, y, x2, y2 = map(float, item["frame"]["box"])
        if not (0 <= x < x2 <= 1 and 0 <= y < y2 <= 1):
            raise ValueError("Invalid crop")
        filters.append(f"drawbox=x=iw*{x}:y=ih*{y}:w=iw*{x2 - x}:h=ih*{y2 - y}:color=yellow:t=3")
    ffmpeg = Path(__file__).resolve().parents[3] / ".toolchain/ffmpeg/bin/ffmpeg.exe"
    result = subprocess.run(
        [
            str(ffmpeg),
            "-v",
            "error",
            "-nostdin",
            "-protocol_whitelist",
            "file,pipe",
            "-f",
            "mov",
            "-enable_drefs",
            "0",
            "-use_absolute_path",
            "0",
            "-threads",
            "1",
            "-i",
            str(path),
            "-an",
            "-frames:v",
            "1",
            "-vf",
            ",".join(filters),
            "-threads",
            "1",
            "-c:v",
            "mjpeg",
            "-f",
            "image2pipe",
            "-",
        ],
        stdin=subprocess.DEVNULL,
        timeout=20,
        capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode or not result.stdout.startswith(b"\xff\xd8") or len(result.stdout) > 3_000_000:
        raise NotReady("The archived frame could not be decoded.")
    return result.stdout


def _coverage(home, cid, shift, table):
    directory = load_config(home).archive_root(home) / cid
    if (directory / "archive.sqlite3").is_file():
        with closing(sqlite3.connect(archive._index(directory).as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='archive_identity'"
            ).fetchone():
                bound = db.execute("SELECT camera_identity FROM archive_identity WHERE id=1").fetchone()
                spec = next((c for c in load_config(home).cameras if c.camera_id == cid), None)
                if bound and (spec is None or bound[0] != camera_identity(spec)):
                    raise NotReady("This archive is linked to a different camera.")
            shift_column = archive._shift_column(db)
            if db.execute(
                f"SELECT 1 FROM epochs e WHERE closed IS NULL AND coalesce({shift_column},'legacy')=? LIMIT 1",
                (shift,),
            ).fetchone():
                raise NotReady("A recording epoch is still open. Reconcile the camera first.")
    count = 0
    for row in archive.iter_segments(directory):
        if _scope(row) != shift:
            continue
        item = table.execute(
            "SELECT sha,started,duration FROM media WHERE epoch=? AND seq=?", (row["epoch"], row["sequence"])
        ).fetchone()
        if not item or tuple(item) != (row["sha256"], row["started_at"], row["duration_seconds"]):
            raise NotReady("Archive and analysis catalogs differ. Reconcile before closing this shift.")
        count += 1
    if count != table.execute("SELECT count(*) FROM media").fetchone()[0]:
        raise NotReady("Archive coverage is incomplete. Reconcile before closing this shift.")
    gaps = [row for row in archive.iter_gaps(directory) if _scope(row) == shift]
    backfills = [row for row in archive.iter_backfills(directory) if _scope(row) == shift]
    windows = []
    frontier = None
    for row in table.execute("SELECT started,duration FROM media ORDER BY started"):
        at = _utc(row["started"])
        if frontier and (at - frontier).total_seconds() > 0.25:
            windows.append(dict(start=frontier.isoformat(), end=at.isoformat()))
        frontier = max(frontier or at, at + timedelta(seconds=row["duration"]))
    return dict(
        segments=count,
        gaps=gaps,
        backfills=backfills,
        uncovered_over_250ms=windows,
        scope="Recorded media bounds only. Time before the first or after the last sealed frame is unverified.",
        verification="Catalog SHA, file size and modification time compared. No fresh bulk media rehash.",
    )


def _write_csv(package, name, header, rows, inventory):
    digest = hashlib.sha256()
    count = 0
    with package.open(name, "w", force_zip64=True) as dest:

        class Sink:
            def write(self, text):
                data = text.encode("utf-8")
                digest.update(data)
                dest.write(data)
                return len(text)

        writer = csv.writer(Sink())
        writer.writerow(header.split())
        for row in rows:
            writer.writerow(_string(x) for x in row)
            count += 1
    inventory[name] = dict(rows=count, sha256=digest.hexdigest())


def _write_zip(home, cid, shift, zip_file):
    with frozen(home, cid, shift) as (table, scope):
        coverage = _coverage(home, cid, shift, table)
        inventory = {}

        def write(name, header, rows):
            _write_csv(
                zip_file, name, "camera_id shift_id " + header, ((cid, shift, *r) for r in rows), inventory
            )

        write(
            "segments.csv",
            "epoch sequence sha256 started_utc seconds origin session_id frame_offset frames discontinuity session_break",
            table.execute("SELECT * FROM media ORDER BY started,epoch,seq"),
        )
        write(
            "tracks.csv",
            "session_id track_id first_frame last_frame automatic_class effective_class reason conflict supporting_views "
            "revision reviewer native_label native_votes itc_auto itc_effective itc_reason reviewer_evidence",
            table.execute(f"""SELECT session,tid,first_frame,last_frame,auto,coalesce(manual,auto),reason,
                         conflict,support,revision,reviewer,native_label,native_votes,itc_auto,{ITC_EFFECTIVE},
                         itc_reason,reviewer_evidence FROM tracks ORDER BY session,tid"""),
        )
        write(
            "reviews.csv",
            "session_id track_id revision decision reviewer saved_utc reviewer_evidence",
            table.execute("SELECT * FROM revisions ORDER BY session,tid,revision"),
        )
        write(
            "review_queue.csv",
            "session_id track_id automatic_class reason conflict supporting_views review_revision human_label epoch "
            "sequence frame_evidence_json repeat_crossing native_label itc_auto itc_effective itc_reason",
            table.execute(f"""SELECT session,tid,auto,reason,conflict,support,revision,manual,epoch,seq,frame,repeat_crossing,
                   native_label,itc_auto,{ITC_EFFECTIVE},itc_reason
                   FROM tracks t WHERE {REVIEW_ELIGIBLE} ORDER BY session,tid"""),
        )
        directional = Counter()

        def events(detailed, counts):
            auto = ITC_AUTO if detailed else "auto"
            effective = ITC_EFFECTIVE if detailed else "coalesce(t.manual,t.auto)"
            for row in table.execute(f"""SELECT e.session,e.tid,e.ordinal,e.utc,e.direction,e.epoch,e.seq,m.origin,
                      {auto},{effective} AS effective,t.revision
                      FROM events e JOIN tracks t ON t.session=e.session AND t.tid=e.tid
                      JOIN media m ON m.epoch=e.epoch AND m.seq=e.seq ORDER BY e.utc,e.session,e.tid,e.ordinal"""):
                local = _utc(row["utc"]).astimezone(DUBAI)
                period = local.replace(minute=local.minute // 15 * 15, second=0, microsecond=0).isoformat()
                counts[period, row["direction"], row["origin"], row["effective"]] += 1
                if not detailed:
                    directional[row["direction"]] += 1
                yield (*row, local.isoformat())

        for prefix in ("", "itc_"):
            counts = Counter()
            write(
                prefix + "events.csv",
                "session_id track_id crossing_index crossed_utc direction epoch sequence origin "
                "automatic_class effective_class revision crossed_dubai",
                events(bool(prefix), counts),
            )
            write(
                prefix + "directional_15min.csv",
                "interval_start_dubai direction origin effective_class crossings",
                ((*key, n) for key, n in sorted(counts.items())),
            )
            if sum(counts.values()) != scope["events"]:
                raise ValueError("Event reconciliation failed")
        profiles = dict(table.execute("SELECT coalesce(manual,auto),count(*) FROM tracks GROUP BY 1"))
        manifest = dict(
            schema_version=1,
            created_utc=archive.utc(),
            field_accepted=False,
            scope=scope,
            coverage=coverage,
            classes_after_review=profiles,
            itc_track_classes=dict(table.execute(f"SELECT {ITC_EFFECTIVE},count(*) FROM tracks GROUP BY 1")),
            itc_codes=DETAILED_CLASSES,
            itc_policy="Use itc_events.csv for detailed classes. Legacy broad decisions remain UNKNOWN there. "
                       "Count either event file once. Both represent the same crossings. Project approval required.",
            events_by_direction=dict(directional),
            intervals="Asia/Dubai. Half-open 15-minute bins. Only observed crossings are listed. Missing bins do not establish zero flow.",
            review_policy="Latest automatic class per tracker session and track. Human decisions override only that key.",
            files=inventory,
        )
        zip_file.writestr("manifest.json", json.dumps(manifest, allow_nan=False, indent=2))


def check_transfer_idle(home):
    """Require all cameras in this field home stopped, including those outside the HSR plan."""
    from .hsr_schedule import armed

    if (home / "field.sqlite3").exists():
        with FieldStore(home).db() as db:
            if armed(db):
                raise NotReady("Disarm the survey schedule before exporting.")
            for (cid,) in db.execute("SELECT camera FROM controls"):
                _check_idle(db, cid)


@protected_export
def package(home, cid, shift):
    check_transfer_idle(home)
    data = tempfile.TemporaryFile(mode="w+b", dir=home)
    try:
        with zipfile.ZipFile(data, "w", compression=zipfile.ZIP_DEFLATED) as output:
            _write_zip(home, cid, shift, output)
        data.seek(0)
        return data
    except BaseException:
        data.close()
        raise
