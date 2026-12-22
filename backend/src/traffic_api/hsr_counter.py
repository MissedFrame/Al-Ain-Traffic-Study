"""Wide classified counter CSVs and optional, opaque native files. No hardware drivers."""

from __future__ import annotations

from collections import Counter
import csv
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import io
import json
import re
from typing import Literal

from pydantic import Field, ValidationError

from . import hsr_atc as tubes
from .hsr_project import DUBAI, Strict, load_plan, quarter


MAX_PROFILE = 64 * 1024
ADAPTER = "hsr-counter-v1"


class Columns(Strict):
    link: str
    timestamp: str
    direction: str
    total: str
    serial: str | None = None


class Profile(Strict):
    schema_version: int = Field(ge=1, le=1)
    link_id: str
    source_link: str | None = None
    counter_model: str
    serial: str
    operator: str
    calibration_reference: str
    clock_reference: str
    delimiter: Literal[",", ";", "\t"] = ","
    timestamp: Literal["start", "end"]
    time_basis: Literal["Dubai", "UTC"]
    date_format: Literal["iso", "day_first", "month_first"] = "iso"
    interval_minutes: int
    columns: Columns
    directions: dict[str, str] = Field(min_length=1, max_length=12)
    classes: dict[str, str] = Field(min_length=1, max_length=128)
    ignored_columns: list[str] = Field(default_factory=list, max_length=64)
    expected_total: int | None = Field(default=None, ge=0)
    native_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    def headers(self):
        return [*self.columns.model_dump(exclude_none=True).values(), *self.classes, *self.ignored_columns]

    def check(self, plan, site):
        if self.link_id != site.id:
            raise ValueError("Counter profile does not match the selected ATC link")
        if self.interval_minutes not in (1, 3, 5, 15):
            raise ValueError("Use 1, 3, 5 or 15 minute counter intervals")
        headers = self.headers()
        if len(set(headers)) != len(headers):
            raise ValueError("Use distinct counter column names")
        labels = [
            self.source_link or self.link_id, self.counter_model, self.serial, self.operator,
            self.calibration_reference, self.clock_reference, *headers, *self.directions,
            *self.classes.values(),
        ]
        if self.source_link == "" or any(tubes.identifier(v) != v for v in labels):
            raise ValueError("Invalid counter label or evidence reference")
        for mapping in (self.directions, self.classes):
            if len(set(mapping.values())) != len(mapping):
                raise ValueError("Use one-to-one counter code mappings")
        if set(self.directions.values()) != set(site.directions):
            raise ValueError("Map every direction for the selected link exactly once")
        if plan.mapping.tube_classes and set(self.classes.values()) != set(plan.mapping.tube_classes):
            raise ValueError("Map every project tube class exactly once")
        if any(k.upper() == "UNKNOWN" and v != "UNKNOWN" for k, v in self.classes.items()):
            raise ValueError("Preserve UNKNOWN as a separate unresolved class")


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate counter profile key")
        result[key] = value
    return result


def _profile(value):
    try:
        if isinstance(value, dict):
            if len(json.dumps(value, allow_nan=False)) > MAX_PROFILE:
                raise ValueError("Counter profile exceeds 64 KiB")
        elif isinstance(value, bytes) and 0 < len(value) <= MAX_PROFILE:
            value = json.loads(value.decode("utf-8-sig"), object_pairs_hook=_unique)
        else:
            raise ValueError("Supply a counter profile as JSON up to 64 KiB")
        return Profile.model_validate(value)
    except ValidationError as exc:
        field = next(iter(exc.errors(include_input=False)[0]["loc"]), None)
        if field in Profile.model_fields:
            raise ValueError(f"Missing or invalid counter profile field '{field}'") from None
        raise ValueError("Check counter profile keys and schema version") from None
    except (TypeError, UnicodeError, RecursionError, json.JSONDecodeError):
        raise ValueError("Invalid UTF-8 counter profile JSON") from None


def _start(text, profile):
    # An explicit offset must agree with the declared time basis. Never round sensor times.
    match = re.fullmatch(
        r"([0-9/-]+)[ T]([0-9]{2}:[0-9]{2})(?::00)?(Z|\+00:00|\+04:00)?", text
    )
    if not match:
        raise ValueError("Expected a whole-minute counter timestamp")
    date, clock, offset = match.groups()
    dubai = profile.time_basis == "Dubai"
    if offset and offset not in (("+04:00",) if dubai else ("Z", "+00:00")):
        raise ValueError("Timestamp offset disagrees with counter time basis")
    fmt = {"iso": "%Y-%m-%d", "day_first": "%d/%m/%Y", "month_first": "%m/%d/%Y"}[profile.date_format]
    try:
        stamp = datetime.strptime(f"{date} {clock}", fmt + " %H:%M")
    except ValueError:
        raise ValueError("Invalid date or time for the counter profile") from None
    stamp = stamp.replace(tzinfo=DUBAI if dubai else timezone.utc).astimezone(DUBAI)
    if stamp.minute % profile.interval_minutes:
        raise ValueError("Misaligned counter interval")
    if profile.timestamp == "end":
        stamp -= timedelta(minutes=profile.interval_minutes)
    return stamp


def _count(text):
    if not re.fullmatch(r"[0-9]{1,9}", text):
        raise ValueError("Expected a non-negative integer counter value")
    return int(text)


def _normalize(data, p, scheduled):
    reader = csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""), delimiter=p.delimiter, strict=True)
    header = next(reader, [])
    expected = p.headers()
    if len(header) != len(expected) or set(header) != set(expected):
        raise ValueError("Counter CSV headers must match the profile including ignored columns")
    columns = p.columns
    buckets = {}
    source_rows = total = 0
    for source_rows, values in enumerate(reader, 1):
        try:
            if len(values) != len(header):
                raise ValueError("Inconsistent counter CSV column count")
            row = dict(zip(header, (v.strip() for v in values), strict=True))
            if row[columns.link] != (p.source_link or p.link_id):
                raise ValueError("Unexpected counter link")
            if columns.serial and row[columns.serial] != p.serial:
                raise ValueError("Unexpected counter serial")
            direction = p.directions.get(row[columns.direction])
            if not direction:
                raise ValueError("Unmapped counter direction")
            start = _start(row[columns.timestamp], p)
            base = quarter(start)
            if base not in scheduled:
                raise ValueError("Counter interval outside the planned week")
            ticks, counts = buckets.setdefault((base, direction), (set(), Counter()))
            if len(buckets) * len(p.classes) > tubes.MAX_ROWS:
                raise ValueError("Split imports into at most 500,000 normalized observations per file")
            if start in ticks:
                raise ValueError("Duplicate counter interval and direction")
            ticks.add(start)
            cells = {code: _count(row[key]) for key, code in p.classes.items()}
            measured = _count(row[columns.total])
            if sum(cells.values()) != measured:
                raise ValueError("Counter total differs from class sum")
            counts.update(cells)
            total += measured
        except (ValueError, OverflowError) as exc:
            raise ValueError(f"Counter CSV row {source_rows + 1}: {exc}") from exc
    if not buckets:
        raise ValueError("Counter CSV has no data rows")
    if p.expected_total is not None and p.expected_total != total:
        raise ValueError("File total differs from the supplied counter total")
    by_class = Counter()
    by_direction = Counter()
    quarters = Counter()
    for (base, direction), (ticks, counts) in buckets.items():
        if len(ticks) * p.interval_minutes != 15:
            raise ValueError(f"Incomplete {direction} counter quarter at {base.isoformat()}")
        if max(counts.values()) > 999_999_999:
            raise ValueError("Quarterly counter class count exceeds nine digits")
        by_class.update(counts)
        by_direction[direction] += sum(counts.values())
        quarters[direction] += 1
    audit = dict(
        total=total, source_rows=source_rows, class_totals=dict(by_class),
        direction_totals=dict(by_direction), direction_quarters=dict(quarters),
        native_sha256=p.native_sha256,
    )

    def records():
        for (base, direction), (_, counts) in sorted(buckets.items()):
            for code, count in sorted(counts.items()):
                yield p.link_id, base.isoformat(), direction, code, count

    return records, audit


def _cell_hash(rows):
    digest = sha256()
    for row in rows:
        digest.update(json.dumps(tuple(row), separators=(",", ":")).encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def _metadata_hash(meta):
    # Detect accidental changes to the recorded interpretation as well as its source bytes.
    data = {k: meta.get(k) for k in ("adapter", "profile", "audit")}
    return sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()


def _check_cells(db, digest, meta):
    rows = db.execute(
        "SELECT link_id,start_local,direction,vehicle_class,count FROM observations "
        "WHERE sha256=? ORDER BY 1,2,3,4", (digest,)
    )
    if _cell_hash(rows) != meta["audit"]["cells_sha256"]:
        raise ValueError("Stored counter observations failed integrity check")


def _native(db, digest, expected):
    row = db.execute(
        "SELECT source_name,content FROM counter_native WHERE upload_sha256=? AND sha256=?", (digest, expected)
    ).fetchone()
    if not row or sha256(row["content"]).hexdigest() != expected:
        raise ValueError("Native counter file failed integrity check")
    return row


def ingest_counter(home, site_id, data, filename, profile, *, native=None, native_name=None):
    """Import exactly one link's original CSV, normalized cells and optional device evidence."""
    if not isinstance(data, bytes) or not 0 < len(data) <= tubes.MAX_UPLOAD:
        raise ValueError("Supply a nonempty CSV file up to 32 MiB")
    filename = tubes._filename(filename)
    p = _profile(profile)
    plan, _ = load_plan(home)
    site = next((s for s in plan.sites if s.id == site_id and s.kind == "ATC"), None)
    if not site:
        raise ValueError("Choose a tube link from this project")
    p.check(plan, site)
    if native is not None or native_name is not None or p.native_sha256:
        if not isinstance(native, bytes) or not 0 < len(native) <= tubes.MAX_UPLOAD:
            raise ValueError("Supply a nonempty native counter file up to 32 MiB")
        native_name = tubes._filename(native_name)
        if sha256(native).hexdigest() != p.native_sha256 or native == data:
            raise ValueError("Supply distinct native evidence matching the profile native_sha256")
    try:
        records, audit = _normalize(data, p, set(plan.quarters(site)))
    except (UnicodeError, csv.Error):
        raise ValueError("Invalid UTF-8 counter CSV") from None
    audit["cells_sha256"] = _cell_hash(records())
    meta = dict(adapter=ADAPTER, profile=p.model_dump(), audit=audit)
    meta["metadata_sha256"] = _metadata_hash(meta)
    with tubes.snapshot(plan.storage(home), create=True) as db:
        db.execute("CREATE INDEX IF NOT EXISTS observations_source ON observations(sha256)")
        item = tubes._store(db, data, filename, meta, records())
        digest = item["sha256"]
        if item["duplicate"]:
            _check_cells(db, digest, meta)
        if native is not None:
            db.execute("""CREATE TABLE IF NOT EXISTS counter_native(
                upload_sha256 TEXT PRIMARY KEY REFERENCES uploads(sha256),
                sha256 TEXT UNIQUE NOT NULL, source_name TEXT NOT NULL, content BLOB NOT NULL)""")
            if item["duplicate"]:
                _native(db, digest, p.native_sha256)
            else:
                if db.execute("SELECT 1 FROM counter_native WHERE sha256=?", (p.native_sha256,)).fetchone():
                    raise ValueError("This native counter file is already linked to another CSV")
                db.execute(
                    "INSERT INTO counter_native VALUES (?,?,?,?)",
                    (digest, p.native_sha256, native_name, native),
                )
        return {**item, "counter": audit}


def export_counter(db, archive, item):
    """Attach verified counter provenance to raw/tubes.json in the same database snapshot."""
    meta = item["column_map"]
    if not isinstance(meta, dict):
        raise ValueError("Invalid stored ATC mapping")
    if set(meta) == set(tubes.COLUMNS):
        return
    if meta.get("adapter") != ADAPTER or meta.get("metadata_sha256") != _metadata_hash(meta):
        raise ValueError("Stored counter metadata failed integrity check")
    _check_cells(db, item["sha256"], meta)
    item["column_map"] = meta["profile"]["columns"]
    item["counter"] = meta
    expected = meta["profile"]["native_sha256"]
    if expected:
        source = _native(db, item["sha256"], expected)
        meta["native_name"] = source["source_name"]
        meta["native_path"] = "raw/tubes/" + expected + ".bin"
        archive.space(len(source["content"]))
        archive.add(meta["native_path"], source["content"])
