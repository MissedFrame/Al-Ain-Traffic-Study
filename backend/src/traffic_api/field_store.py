"""Private field configuration and durable handoff between capture, inference and the owner UI."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import sqlite3
import time
from contextlib import closing, contextmanager, nullcontext
from itertools import batched
from uuid import UUID, uuid4
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .field_movements import survey_settings
from .field_workload import capture
from .field_profile import (
    CAMERA_ID_PATTERN,
    MAX_CAMERAS,
    DEFAULT_BATCH_SIZE,
    DEFAULT_CAPACITY_PROFILE,
    DEFAULT_COMPACT_PREPARE,
    DEFAULT_REQUESTS,
    validate_options,
    with_profile_defaults,
)

CameraID = Annotated[str, Field(pattern=CAMERA_ID_PATTERN)]
NETWORKS = tuple(ipaddress.ip_network(s) for s in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
HEARTBEAT_LIMIT = 12
_PROFILE_KEYS = {"requests", "capacity_profile", "compact_prepare"}
_FINGERPRINT_OMISSIONS = {"capacity_profile": False, "compact_prepare": False, "detector_backend": "openvino",
                          "defer_analysis_during_capture": False}


class CameraSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    camera_id: CameraID
    name: str = Field(min_length=1, max_length=60, pattern=r"^[^@\r\n/\\:]+$")
    site: str | None = Field(default=None, min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_.-]+$")
    main: str
    sub: str | None = None
    line: list[Annotated[float, Field(ge=0, le=1)]] | None = Field(default=None, min_length=4, max_length=4)
    movement: dict | None = None
    calibration_id: str | None = None
    clock_offset_ms: int | None = None
    sync_checked_at: str | None = None
    sync_uncertainty_ms: int | None = None
    max_mbps: float = Field(default=8, gt=0, le=100)
    scene_profile: Literal["coverage", "dense", "dense_recovery", "hsr_precision", "parallel_precision", "dense_precision", "overhead_precision", "overhead", "overhead_consensus"] | None = None

    @field_validator("main", "sub")
    @classmethod
    def private_source(cls, v):
        if v is None:
            return v
        url = urlsplit(v)
        address = ipaddress.IPv4Address(url.hostname or "")
        if (
            url.scheme not in {"rtsp", "rtsps"}
            or len(v) > 2048
            or url.fragment
            or any(ord(c) <= 32 for c in v)
            or "\\" in v
            or url.port == 0
            or (str(address) != "127.0.0.1" and not any(address in net for net in NETWORKS))
        ):
            raise ValueError("Use a private RTSP IPv4 camera address")
        return v

    @model_validator(mode="after")
    def valid_geometry(self):
        if self.line and self.line[:2] == self.line[2:]:
            raise ValueError("Counting line must have distinct endpoints")
        if self.main == self.sub:
            raise ValueError("Provide a separate preview stream or omit it")
        survey_settings(self.model_dump())
        return self


def camera_identity(spec):
    url = urlsplit(spec.main)
    source = [
        spec.camera_id,
        spec.site,
        url.scheme,
        url.hostname,
        url.port or 554,
        url.path,
        url.query,
        spec.line,
    ]
    if settings := survey_settings(spec.model_dump()):
        source.append(json.dumps(settings, sort_keys=True))
    return hashlib.sha256(json.dumps(source).encode()).hexdigest()


def binding(spec, archive):
    return hashlib.sha256(json.dumps([camera_identity(spec), str(archive)]).encode()).hexdigest()


class WorkerSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    worker_id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,39}$")
    # An existing, host-key-pinned SSH alias. No arbitrary command or shell interpolation.
    ssh_alias: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,100}$")


class FieldConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    cameras: list[CameraSpec] = Field(min_length=1, max_length=MAX_CAMERAS)
    relay_port: int = Field(default=18555, ge=1024, le=65535)
    segment_seconds: int = Field(default=5, ge=2, le=60)
    reserve_gib: int = Field(default=10, ge=1, le=100000)
    shift_hours: float = Field(default=24.0, gt=0, le=168)
    defer_analysis_during_capture: bool = False
    archive: str | None = None
    batch_size: Literal[1, 4] = DEFAULT_BATCH_SIZE
    requests: Literal[1, 2, 3] = DEFAULT_REQUESTS
    capacity_profile: bool = DEFAULT_CAPACITY_PROFILE
    compact_prepare: bool = DEFAULT_COMPACT_PREPARE
    detector_backend: Literal["openvino", "cuda"] = "openvino"
    crossing_review: bool = False
    workers: list[WorkerSpec] = Field(default_factory=list, max_length=10)
    local_worker: bool = True

    @model_validator(mode="after")
    def unique(self):
        # Keep model_fields_set intact. Only omitted settings may be resolved
        # from a previously commissioned camera catalog.
        keys = self.model_fields_set & (_PROFILE_KEYS | {"batch_size", "detector_backend"})
        effective = with_profile_defaults(self.model_dump(include=keys))
        for key in _PROFILE_KEYS - self.model_fields_set:
            object.__setattr__(self, key, effective[key])
        validate_options(self)
        if any(s.scene_profile for s in self.cameras) and (
            self.detector_backend != "openvino" or self.batch_size != 1 or self.crossing_review
        ):
            raise ValueError("Scene comparisons require OpenVINO, batch one and no crossing review.")
        if len({s.camera_id for s in self.cameras}) != len(self.cameras):
            raise ValueError("Duplicate field camera ID")
        if not (self.workers or self.local_worker):
            raise ValueError("Enable a local worker or assign one or more analysis nodes")
        if len({w.worker_id.casefold() for w in self.workers} | {"local"}) != len(self.workers) + 1 or len(
            {w.ssh_alias.casefold() for w in self.workers}
        ) != len(self.workers):
            raise ValueError("Duplicate worker ID or SSH target")
        paths = set()
        for spec in self.cameras:
            for source in (spec.main, spec.sub):
                if source is not None:
                    url = urlsplit(source)
                    key = (url.hostname, url.port or 554, url.path, url.query)
                    if key in paths or key[:2] == ("127.0.0.1", self.relay_port):
                        raise ValueError("Duplicate or recursive source")
                    paths.add(key)
        return self

    def archive_root(self, home):
        path = Path(self.archive) if self.archive else home / "recordings"
        if (
            not path.is_absolute()
            or path == Path(path.anchor)
            or str(path).startswith("\\\\")
            or path.resolve() != path
        ):
            raise ValueError("Select a dedicated absolute local archive directory without links")
        return path

    @property
    def fingerprint(self):
        # Preserve the original fingerprint of already installed, line-only fleets.
        optional = ("movement", "calibration_id", "clock_offset_ms", "sync_checked_at", "sync_uncertainty_ms", "scene_profile")
        missing = {
            i: {key for key in optional if getattr(spec, key) is None} for i, spec in enumerate(self.cameras)
        }
        excluded = {"cameras": missing}
        # This is the historic wire contract, independent of installation
        # defaults. A plan commissioned under an earlier release must hash
        # identically after its settings become explicit.
        for key, omitted in _FINGERPRINT_OMISSIONS.items():
            if getattr(self, key) == omitted:
                excluded[key] = True
        return hashlib.sha256(self.model_dump_json(exclude=excluded).encode()).hexdigest()

    def resolve_catalog(self, fingerprint):
        """Pin omitted fields only when a complete historical configuration matches.

        The pre-capacity release used one CPU request, followed by two.
        Capacity flags were opt-in on the latter. Never infer an absent
        opt-in flag, or replace an explicit operator choice from history.
        """
        missing = _PROFILE_KEYS - self.model_fields_set
        if not missing or self.fingerprint == fingerprint:
            return self
        for requests in (2, 1):
            defaults = dict(requests=requests, capacity_profile=False, compact_prepare=False)
            previous = self.model_copy(update={k: defaults[k] for k in missing})
            if requests == 1 and ("requests" not in missing or previous.capacity_profile or previous.compact_prepare):
                continue
            try:
                validate_options(previous)
            except ValueError:
                continue
            if previous.fingerprint == fingerprint:
                return previous
        return self

    def matches_catalog(self, fingerprint, *, offline=False):
        """An active owner must match the effective profile exactly."""
        effective = self.resolve_catalog(fingerprint) if offline else self
        return fingerprint == effective.fingerprint


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    camera_id: CameraID | Literal["all"]
    action: Literal["record", "record_analyze", "stop", "analyze", "pause"]


def field_home(root):
    return Path(os.environ.get("ALAIN_FIELD_HOME") or (root / "data/field")).absolute()


def load_config(home):
    path = home / "cameras.json"
    if path.resolve() != path or path.stat().st_size > 65536:
        raise ValueError("Invalid field config path or length")
    conf = FieldConfig.model_validate_json(path.read_text(encoding="utf-8-sig"))
    conf.archive_root(home)
    catalog = home / "field.sqlite3"
    if _PROFILE_KEYS - conf.model_fields_set and catalog.exists():
        if catalog.resolve() != catalog or not catalog.is_file():
            raise ValueError("Invalid field catalog path")
        try:
            with closing(sqlite3.connect(catalog.as_uri() + "?mode=ro", uri=True)) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='service'").fetchone():
                    row = db.execute("SELECT config FROM service WHERE id=1").fetchone()
                    if row:
                        conf = conf.resolve_catalog(row[0])
        except sqlite3.Error as exc:
            raise ValueError("Cannot confirm the installed field profile") from exc
    return conf


def blank_analysis(config=None):
    return dict(
        enabled=False,
        state="idle",
        pending=0,
        error=None,
        frames=0,
        tracks=0,
        counts={k: 0 for k in ("LV", "MV", "HV", "MC", "UNKNOWN")},
        crossings=None,
        movements=None,
        movement_kind=None,
        movement_quality=None,
        uvh_samples=0,
        session_id=None,
        lag_seconds=None,
        backlog_seconds=0.0,
        oldest_pending_seconds=None,
        processing_fps=None,
        result_delay_seconds=None,
        latest_live_at=None,
        latest_recovery_at=None,
        recovery_pending=0,
        worker_id=None,
        batch_size=config.batch_size if config else DEFAULT_BATCH_SIZE,
        requests=config.requests if config else DEFAULT_REQUESTS,
        capacity_profile=config.capacity_profile if config else DEFAULT_CAPACITY_PROFILE,
        compact_prepare=config.compact_prepare if config else DEFAULT_COMPACT_PREPARE,
        detector_backend=config.detector_backend if config else "openvino",
        latest_result_profile=None,
        crossing_review=config.crossing_review if config else False,
        worker_mode="local",
    )


class FieldStore:
    """Only the field service creates the DB. Dashboard writes desired state, never RTSP URLs."""

    def __init__(self, home):
        self.home = home
        self.path = home / "field.sqlite3"
        self._config = None

    @contextmanager
    def db(self, *, init=False):
        if self.path.resolve() != self.path:
            raise ValueError("Field catalog cannot be a link")
        conn = sqlite3.connect(
            self.path.as_uri() + ("?mode=rwc" if init else "?mode=rw"),
            uri=True,
            timeout=getattr(self, "busy_timeout", 4),
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @staticmethod
    def _counters(db):
        # Reconcile at startup, then maintain O(1) backlog reads in the same transaction as each change.
        db.execute("""CREATE TABLE IF NOT EXISTS field_depth(
                   camera TEXT PRIMARY KEY, pending INTEGER, recovered INTEGER, failed INTEGER)""")
        db.execute("DELETE FROM field_depth")
        db.execute("""INSERT INTO field_depth SELECT camera, sum(state='queued'),
                    sum(state='queued' AND origin='backfill'),sum(state='failed')
                    FROM segments GROUP BY camera""")
        for event, steps in (
            ("INSERT", ("NEW",)),
            ("DELETE", ("OLD",)),
            ("UPDATE OF camera,state,origin", ("OLD", "NEW")),
        ):
            statements = ""
            for ref in steps:
                sign = 1 if ref == "NEW" else -1
                statements += f"""
                    INSERT INTO field_depth VALUES({ref}.camera,
                       {sign}*({ref}.state='queued'),
                       {sign}*({ref}.state='queued' AND {ref}.origin='backfill'),
                       {sign}*({ref}.state='failed'))
                    ON CONFLICT(camera) DO UPDATE SET pending=pending+excluded.pending,
                       recovered=recovered+excluded.recovered,failed=failed+excluded.failed;
                """
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS field_depth_{event.split()[0]}
                          AFTER {event} ON segments BEGIN {statements} END""")
        db.execute("CREATE INDEX IF NOT EXISTS by_wait ON segments(camera,state,started)")
        # A separate trigger-maintained counter keeps legacy depth rows compatible.
        db.execute("CREATE TABLE IF NOT EXISTS field_seconds(camera TEXT PRIMARY KEY, total REAL)")
        db.execute("DELETE FROM field_seconds")
        db.execute("""INSERT INTO field_seconds SELECT camera, sum(seconds)
                    FROM segments WHERE state='queued' GROUP BY camera""")
        for event, steps in (("INSERT", ("NEW",)), ("DELETE", ("OLD",)),
                             ("UPDATE OF camera,state,seconds", ("OLD", "NEW"))):
            sql = ""
            for ref in steps:
                sign = 1 if ref == "NEW" else -1
                sql += f"""INSERT INTO field_seconds VALUES({ref}.camera,
                       {sign} * coalesce({ref}.seconds, 0) * ({ref}.state='queued'))
                       ON CONFLICT(camera) DO UPDATE SET total=total+excluded.total;"""
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS field_seconds_{event.split()[0]}
                          AFTER {event} ON segments BEGIN {sql} END""")

    def initialize(self, config):
        with self.db(init=True) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS service(id INTEGER PRIMARY KEY, updated REAL, config TEXT, message TEXT);
                CREATE TABLE IF NOT EXISTS controls(camera TEXT PRIMARY KEY, until REAL, enabled INTEGER,
                    snapshot TEXT, source TEXT, error TEXT);
                CREATE TABLE IF NOT EXISTS segments(
                    id INTEGER PRIMARY KEY, camera TEXT, epoch TEXT, seq INTEGER,
                    path TEXT, sha TEXT, seconds REAL, started TEXT, line TEXT, state TEXT,
                    result TEXT, problem TEXT, UNIQUE(camera, epoch, seq));
                CREATE TABLE IF NOT EXISTS field_checkpoints(
                    camera TEXT PRIMARY KEY, segment_id INTEGER NOT NULL,
                    position INTEGER NOT NULL, payload TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS by_state ON segments(camera, state, id);
                CREATE INDEX IF NOT EXISTS by_camera ON segments(camera, id);
            """)
            db.execute("BEGIN IMMEDIATE")
            for table, columns in (
                ("controls", dict(shift_id="TEXT", request_id="TEXT", action="TEXT")),
                (
                    "segments",
                    dict(
                        archive_id="INTEGER",
                        shift_id="TEXT",
                        discontinuity="INTEGER DEFAULT 0",
                        source_pts_discontinuity="INTEGER DEFAULT 0",
                        origin="TEXT DEFAULT 'live'",
                    ),
                ),
            ):
                existing = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
                for name, kind in columns.items():
                    if name not in existing:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
                        if name == "origin":
                            db.execute("UPDATE segments SET origin='backfill' WHERE substr(epoch,15,1)='5'")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS by_archive ON segments(camera,archive_id)")
            db.execute(
                "CREATE INDEX IF NOT EXISTS by_origin ON segments(camera,state,origin,started DESC,id DESC)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS by_dispatch ON segments(camera,state,coalesce(archive_id,id))"
            )
            db.execute("CREATE INDEX IF NOT EXISTS by_shift ON segments(camera,shift_id,id)")
            self._counters(db)
            from .hsr_schedule import reset

            reset(db)
            db.execute("INSERT OR REPLACE INTO service VALUES(1,0,?,NULL)", (config.fingerprint,))
            db.execute(
                "UPDATE controls SET until=0, enabled=0, snapshot=NULL, error=NULL, request_id=NULL, action=NULL"
            )
            for spec in config.cameras:
                db.execute(
                    "INSERT OR IGNORE INTO controls(camera,until,enabled) VALUES(?,0,0)", (spec.camera_id,)
                )
                # A field identity must not silently merge another site into existing evidence.
                sid = binding(spec, config.archive_root(self.home))
                legacy = hashlib.sha256(
                    json.dumps([spec.main, spec.line, str(config.archive_root(self.home))]).encode()
                ).hexdigest()
                prev = db.execute("SELECT source FROM controls WHERE camera=?", (spec.camera_id,)).fetchone()[
                    0
                ]
                if (
                    prev
                    and prev != sid
                    and (prev != legacy or survey_settings(spec.model_dump()))
                    and db.execute(
                        "SELECT 1 FROM segments WHERE camera=? LIMIT 1", (spec.camera_id,)
                    ).fetchone()
                ):
                    raise ValueError("Use a separate field home for a changed camera or geometry")
                db.execute("UPDATE controls SET source=? WHERE camera=?", (sid, spec.camera_id))
        self._config = config

    def archive_cursor(self, cid):
        with self.db() as db:
            return db.execute(
                "SELECT coalesce(max(archive_id),0) FROM segments WHERE camera=?", (cid,)
            ).fetchone()[0]

    def add(self, spec, segment):
        self.add_many(spec, (segment,))

    def add_many(self, spec, segments):
        line = json.dumps(spec.line)
        for batch in batched(segments, 256):
            with self.db() as db:
                for segment in batch:
                    args = (spec.camera_id, segment["epoch"], segment["sequence"])
                    order = segment.get("archive_id")
                    shift = segment.get("shift_id")
                    broken = int(bool(segment.get("discontinuity")))
                    pts = int(bool(segment.get("source_pts_discontinuity")))
                    origin = "backfill" if UUID(segment["epoch"]).version == 5 else "live"
                    inserted = db.execute(
                        """INSERT INTO segments(camera,epoch,seq,path,sha,seconds,started,line,state,
                                     archive_id,shift_id,discontinuity,origin,source_pts_discontinuity)
                        VALUES(?,?,?,?,?,?,?,?,'queued',?,?,?,?,?) ON CONFLICT(camera,epoch,seq) DO NOTHING""",
                        (
                            *args,
                            str(segment["path"]),
                            segment["sha256"],
                            segment["duration_seconds"],
                            segment["started_at"],
                            line,
                            order,
                            shift,
                            broken,
                            origin,
                            pts,
                        ),
                    )
                    if not inserted.rowcount:
                        old = db.execute(
                            "SELECT * FROM segments WHERE camera=? AND epoch=? AND seq=?", args
                        ).fetchone()
                        if (
                            old["sha"] != segment["sha256"]
                            or old["path"] != str(segment["path"])
                            or old["line"] != line
                            or old["seconds"] != segment["duration_seconds"]
                            or old["started"] != segment["started_at"]
                            or (order is not None and old["archive_id"] not in (None, order))
                            or (shift and old["shift_id"] not in (None, shift))
                        ):
                            raise ValueError("Conflicting segment identity")
                        if order is not None and old["archive_id"] is None:
                            db.execute(
                                "UPDATE segments SET archive_id=?, shift_id=?, discontinuity=?,source_pts_discontinuity=? WHERE id=?",
                                (order, shift, broken, pts, old["id"]),
                            )

    def publish(self, snapshots, message=None):
        with self.db() as db:
            db.executemany(
                "UPDATE controls SET snapshot=? WHERE camera=?",
                [(json.dumps(body, allow_nan=False), key) for key, body in snapshots.items()],
            )
            db.execute("UPDATE service SET updated=?,message=? WHERE id=1", (time.time(), message))

    def offline(self):
        with self.db() as db:
            db.execute("UPDATE controls SET enabled=0, until=0")
            db.execute("UPDATE service SET updated=0 WHERE id=1")

    def control(self, config, command):
        targets = {s.camera_id for s in config.cameras if command.camera_id in ("all", s.camera_id)}
        if not targets:
            raise KeyError("Unknown camera")
        admission = capture() if command.action in ("record", "record_analyze") else nullcontext()
        with admission, self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM service WHERE id=1").fetchone()
            # A newer heartbeat may commit while BEGIN IMMEDIATE waits for its
            # writer. Compare the row with a clock sample from inside this lock.
            now = time.time()
            if (
                not row
                or row["config"] != config.fingerprint
                or row["updated"] == 0
                or not 0 <= now - row["updated"] < HEARTBEAT_LIMIT
            ):
                raise RuntimeError("Start or restart the field service with the current configuration.")
            request = str(uuid4())
            if command.action in ("record", "record_analyze"):
                from .field_service import ensure_capacity

                proposed = {
                    r["camera"]: dict(r) for r in db.execute("SELECT camera,until,enabled FROM controls")
                }
                for cid in targets:
                    if proposed[cid]["until"] <= now:
                        proposed[cid]["until"] = now + config.shift_hours * 3600
                ensure_capacity(config, self.home, proposed, now)
            for cid in targets:
                db.execute(
                    "UPDATE controls SET request_id=?, action=? WHERE camera=?",
                    (request, command.action, cid),
                )
                if command.action in ("record", "record_analyze"):
                    db.execute(
                        "UPDATE controls SET until=?, shift_id=?, error=NULL WHERE camera=? AND until<=?",
                        (now + config.shift_hours * 3600, str(uuid4()), cid, now),
                    )
                if command.action == "stop":
                    db.execute("UPDATE controls SET until=0,error=NULL WHERE camera=?", (cid,))
                if command.action in ("analyze", "record_analyze", "pause"):
                    enabled = int(command.action != "pause")
                    db.execute("UPDATE controls SET enabled=? WHERE camera=?", (enabled, cid))
                    if enabled:
                        db.execute(
                            "UPDATE segments SET state='queued',problem=NULL WHERE camera=? AND state='failed'",
                            (cid,),
                        )

        return request

    def wanted(self, *, queue_hint=False):
        # The scheduler polls every 400 ms. Check all queues on this same connection
        # via the (camera, state, ...) index. Newly sealed clips are visible next poll.
        fields = "camera,until,enabled,error,request_id,action,shift_id"
        if queue_hint:
            fields += """, EXISTS(SELECT 1 FROM segments AS s
                WHERE s.camera=controls.camera AND s.state='queued') AS has_queued"""
        with self.db() as db:
            return {row["camera"]: dict(row) for row in db.execute("SELECT " + fields + " FROM controls")}

    def deny(self, cid, reason, *, disable=False, if_shift=None, if_request_id=None):
        with self.db() as db:
            return bool(
                db.execute(
                    """UPDATE controls SET until=0,error=?,enabled=CASE WHEN ? THEN 0 ELSE enabled END
                    WHERE camera=? AND (? IS NULL OR shift_id=?) AND (? IS NULL OR request_id=?)""",
                    (reason, disable, cid, if_shift, if_shift, if_request_id, if_request_id),
                ).rowcount
            )

    def recent_cost(self, cid):
        with self.db() as db:
            row = db.execute("""SELECT seconds,result FROM segments WHERE camera=? AND state='done'
                                ORDER BY coalesce(archive_id,id) DESC LIMIT 1""", (cid,)).fetchone()
            if row and row["seconds"] and row["seconds"] > 0:
                ms = json.loads(row["result"]).get("dispatch_ms")
                if ms and ms > 0:
                    return min(4.0, max(0.05, ms / (1000 * row["seconds"])))
        return None

    def next_after(self, cid, current):
        if current is None:
            return self.next_segment(cid)
        with self.db() as db:
            row = db.execute("""SELECT path FROM segments WHERE camera=? AND state='queued'
                                AND coalesce(archive_id,id)>? ORDER BY coalesce(archive_id,id),id LIMIT 1""",
                             (cid, current.get("archive_id") or current["id"])).fetchone()
            return dict(row) if row else None

    def next_segment(self, cid):
        with self.db() as db:
            row = db.execute(
                """SELECT * FROM segments WHERE camera=? AND state='queued'
                     ORDER BY coalesce(archive_id,id),id LIMIT 1""",
                (cid,),
            ).fetchone()
            return dict(row) if row else None

    def finish(self, segment, result=None, error=None, *, checkpoint=None):
        with self.db() as db:
            if checkpoint is not None:
                position = segment.get("archive_id") or segment["id"]
                db.execute("BEGIN IMMEDIATE")
                predecessor = db.execute(
                    """SELECT id FROM segments WHERE camera=? AND state='done'
                       AND coalesce(archive_id,id) < ? ORDER BY coalesce(archive_id,id) DESC LIMIT 1""",
                    (segment["camera"], position),
                ).fetchone()
                if (predecessor[0] if predecessor else None) != checkpoint.predecessor_id:
                    raise RuntimeError("Segment predecessor changed before checkpoint commit")
            saved = db.execute(
                "UPDATE segments SET state=?,result=?,problem=? WHERE id=? AND state='queued'",
                ("failed" if error else "done", json.dumps(result, allow_nan=False), error, segment["id"]),
            )
            if checkpoint is not None:
                if saved.rowcount != 1 or error or result["recovery"]["digest"] != checkpoint.digest:
                    raise RuntimeError("Stale or inconsistent checkpoint commit")
                # A later repair of an old failed segment cannot roll back the
                # current camera state. Keep one complete, durable tip per camera.
                db.execute(
                    """INSERT INTO field_checkpoints(camera,segment_id,position,payload)
                       VALUES(?,?,?,?) ON CONFLICT(camera) DO UPDATE SET
                       segment_id=excluded.segment_id,position=excluded.position,payload=excluded.payload
                       WHERE excluded.position >= field_checkpoints.position""",
                    (segment["camera"], segment["id"], position, checkpoint.raw),
                )

    def previous(self, cid, before):
        with self.db() as db:
            row = db.execute(
                """SELECT * FROM segments WHERE camera=? AND state='done'
                    AND coalesce(archive_id,id) < ? ORDER BY coalesce(archive_id,id) DESC LIMIT 1""",
                (cid, before),
            ).fetchone()
            return dict(row) if row else None

    def analysis(self, cid):
        return self.analysis_many((cid,))[cid]

    def analysis_many(self, cameras):
        """Read one coherent fleet summary without opening a database per camera."""
        with self.db() as db:
            db.execute("BEGIN")
            return {cid: self._analysis(db, cid) for cid in cameras}

    def _analysis(self, db, cid):
        def latest(origin):
            return db.execute(
                """SELECT result,started,seconds FROM segments WHERE camera=? AND state='done' AND origin=?
                        ORDER BY started DESC,id DESC LIMIT 1""",
                (cid, origin),
            ).fetchone()

        live, recovered = latest("live"), latest("backfill")
        row = live or recovered
        pending, recovered_count, failed = db.execute(
            "SELECT pending,recovered,failed FROM field_depth WHERE camera=?", (cid,)
        ).fetchone() or (0, 0, 0)
        work = db.execute("SELECT total FROM field_seconds WHERE camera=?", (cid,)).fetchone()
        first = (
            db.execute(
                "SELECT min(started) FROM segments WHERE camera=? AND state='queued'", (cid,)
            ).fetchone()[0]
            if pending
            else None
        )
        from datetime import datetime

        info = blank_analysis(self._config)
        if work and pending:
            info["backlog_seconds"] = round(max(0, work[0] or 0), 3)
        if row:
            result = json.loads(row["result"])
            info.update({key: result[key] for key in ("session_id", "counts", "tracks", "crossings")})
            info.update(frames=result["session_frames"], uvh_samples=result["session_uvh_samples"])
            ms = result.get("dispatch_ms")
            if "automatic_review" in result:
                review = result["automatic_review"]
                info["automatic_review"] = dict(
                    primary_seconds=review["primary_seconds"], review_seconds=review["review_seconds"],
                    before=sum(review["primary_crossing_counts"].values()), after=result["crossings"],
                    unknown=result["crossing_counts"].get("UNKNOWN", 0),
                )
            if ms and ms > 0 and result.get("frames"):
                info["processing_fps"] = round(1000 * result["frames"] / ms, 2)
            if result.get("completed_at") and row["started"]:
                end = datetime.fromisoformat(row["started"]).timestamp() + row["seconds"]
                if result["completed_at"] >= end:
                    info["result_delay_seconds"] = round(result["completed_at"] - end, 2)
            profile = result.get("profile")
            if isinstance(profile, dict) and all(
                k in profile for k in ("batch_size", "requests", "crossing_review")
            ):
                info["latest_result_profile"] = {
                    key: profile[key] for key in ("batch_size", "requests", "crossing_review", "compact_prepare", "detector_backend", "scene_profile") if key in profile
                }
            if result.get("movement_config"):
                info.update(
                    movement_kind=result["movement_config"]["kind"],
                    movements=sum(result["movement_counts"].values()),
                    movement_quality=result["movement_quality"],
                )
        info.update(
            pending=pending,
            failed=failed,
            latest_live_at=live and live["started"],
            latest_recovery_at=recovered and recovered["started"],
            recovery_pending=recovered_count,
        )
        if first:
            age = time.time() - datetime.fromisoformat(first).timestamp()
            if age >= 0:
                info["oldest_pending_seconds"] = info["lag_seconds"] = round(age, 1)
        return info

    def evidence(self, cid):
        """Snapshot a camera's coverage and ordered deltas without disclosing file paths or credentials."""
        with self.db() as db:
            upgraded = "archive_id" in {r[1] for r in db.execute("PRAGMA table_info(segments)")}
            extra = (
                ",archive_id,shift_id,discontinuity,origin,source_pts_discontinuity"
                if upgraded
                else ",NULL AS archive_id,NULL AS shift_id,0 AS discontinuity,0 AS source_pts_discontinuity"
            )
            order = "coalesce(archive_id,id),id" if upgraded else "id"
            for row in db.execute(
                f"""SELECT camera,epoch,seq,sha,started,seconds,line,state,result,problem{extra}
                      FROM segments WHERE camera=? ORDER BY {order}""",
                (cid,),
            ):
                item = dict(row)
                if not upgraded:
                    item["origin"] = "backfill" if UUID(item["epoch"]).version == 5 else "live"
                item["source_pts_discontinuity"] = bool(item["source_pts_discontinuity"])
                item["discontinuity"] = bool(item["discontinuity"])
                item["result"] = json.loads(item["result"]) if item["result"] else None
                item["line"] = json.loads(item["line"])
                yield json.dumps(item, allow_nan=False, separators=(",", ":")) + "\n"
