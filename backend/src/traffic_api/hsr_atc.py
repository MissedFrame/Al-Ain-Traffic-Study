"""Append-only normalized tube observations. The upload and its cells commit together."""

from __future__ import annotations

from contextlib import closing, contextmanager
import csv
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3

from dataset_tools.paths import _absolute_path_without_reparse
from .field_media_archive import _regular

DUBAI = timezone(timedelta(hours=4))
COLUMNS = ("link_id", "start_local", "direction", "vehicle_class", "count")
MAX_UPLOAD = 32 * 1024**2
MAX_ROWS = 500_000


def quarter(text: str) -> str:
    # Avoid loss of precision (e.g. fractions of a second rounded to zero by fromisoformat).
    if not isinstance(text, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:(?:00|15|30|45)(?::00(?:\.0{1,6})?)?(?:\+04:00)?", text
    ):
        raise ValueError("Use quarter-hour starts in Dubai time, e.g. 2027-01-12T06:00:00+04:00")
    try:
        return datetime.fromisoformat(text).replace(tzinfo=DUBAI).isoformat()
    except ValueError:
        raise ValueError("Invalid survey date or time") from None


def identifier(text: str) -> str:
    if (
        not isinstance(text, str)
        or not text.strip()
        or len(text) > 120
        or not text.isprintable()
        or text.strip().startswith(("=", "+", "-", "@"))
    ):
        raise ValueError("Invalid or empty survey identifier")
    return text.strip()


def project_directory(home):
    """Refuse an existing reparse ancestor before creating missing project subdirectories."""
    path = Path(home).absolute()
    missing = []
    while not os.path.lexists(path):
        if path == path.parent:
            raise ValueError("HSR storage volume unavailable")
        missing.append(path.name)
        path = path.parent
    path = _absolute_path_without_reparse(path)
    for part in reversed(missing):
        path = path / part
        path.mkdir(exist_ok=True)
        path = _absolute_path_without_reparse(path)
    return path


@contextmanager
def snapshot(home: Path, *, create=False):
    """Read from a single snapshot, including upload metadata and the exact uploaded bytes."""
    home = Path(home)
    if not create and not home.exists():
        yield None
        return
    path = (project_directory(home) if create else _absolute_path_without_reparse(home)) / "hsr-atc.sqlite3"
    for suffix in ("", "-journal", "-wal", "-shm"):
        side = path.with_name(path.name + suffix)
        if os.path.lexists(side):
            _regular(side)
    if not create and not path.exists():
        yield None
        return
    with closing(
        sqlite3.connect(path.as_uri() + ("?mode=rwc" if create else "?mode=ro"), uri=True, timeout=8)
    ) as db:
        db.row_factory = sqlite3.Row
        with db:
            db.execute("BEGIN IMMEDIATE" if create else "BEGIN")
            if create:
                db.execute("""CREATE TABLE IF NOT EXISTS uploads(
                    sha256 TEXT PRIMARY KEY, source_name TEXT NOT NULL, imported_at TEXT NOT NULL,
                    rows INTEGER NOT NULL, column_map TEXT NOT NULL, content BLOB NOT NULL)""")
                db.execute("""CREATE TABLE IF NOT EXISTS observations(
                    link_id TEXT, start_local TEXT, direction TEXT, vehicle_class TEXT, count INTEGER NOT NULL,
                    sha256 TEXT NOT NULL REFERENCES uploads(sha256),
                    PRIMARY KEY(link_id,start_local,direction,vehicle_class)) WITHOUT ROWID""")
            elif not db.execute("SELECT 1 FROM sqlite_master WHERE name='uploads'").fetchone():
                # A failed first import can leave an empty file.
                yield None
                return
            yield db


def _records(data, mapping, allowed_links, allowed_directions):
    try:
        reader = csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
        header = next(reader, [])
        if (
            len(header) > 128
            or len(set(header)) != len(header)
            or any(not name.strip() for name in header)
            or not set(mapping.values()).issubset(header)
        ):
            raise ValueError("Supply unique CSV headers with all five configured ATC columns")
        index = [header.index(mapping[c]) for c in COLUMNS]
        for i, fields in enumerate(reader, start=2):
            if i > MAX_ROWS + 1:
                raise ValueError("Split tube imports into files of at most 500,000 observations")
            if len(fields) != len(header):
                raise ValueError(f"Inconsistent CSV column count at row {i}")
            link, start, direction, vehicle_class, count = (fields[n].strip() for n in index)
            if allowed_links is not None and link not in allowed_links:
                raise ValueError(f"Unexpected ATC link at row {i}")
            if allowed_directions is not None and direction not in allowed_directions:
                raise ValueError(f"Unexpected ATC direction at row {i}")
            if not re.fullmatch(r"[0-9]{1,9}", count):
                raise ValueError(f"Expected a non-negative integer count at row {i}")
            try:
                yield (
                    identifier(link),
                    quarter(start),
                    identifier(direction),
                    identifier(vehicle_class),
                    int(count),
                )
            except ValueError as exc:
                raise ValueError(f"Row {i}: {exc}") from exc
    except (UnicodeDecodeError, csv.Error):
        raise ValueError("Invalid UTF-8 CSV data") from None


def _filename(name):
    name = identifier(name)
    if "/" in name or "\\" in name or ":" in name:
        raise ValueError("Supply a filename without a path")
    return name


def import_atc(
    home: Path,
    data: bytes,
    *,
    source_name="counts.csv",
    allowed_links=None,
    allowed_directions=None,
    column_map=None,
):
    """Map canonical column names to vendor headers. Replays are idempotent, overlaps are errors."""
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_UPLOAD:
        raise ValueError("Supply a nonempty CSV file up to 32 MiB")
    source_name = _filename(source_name)
    if column_map is not None and (not isinstance(column_map, dict) or set(column_map) - set(COLUMNS)):
        raise ValueError("Invalid ATC column map")
    mapping = {c: identifier((column_map or {}).get(c, c)) for c in COLUMNS}
    if len(set(mapping.values())) != 5:
        raise ValueError("Use five distinct ATC columns")
    with snapshot(home, create=True) as db:
        records = _records(data, mapping, allowed_links, allowed_directions)
        return _store(db, data, source_name, mapping, records)


def _store(db, data, source_name, mapping, records):
    """Share one append-only transaction with any equipment-specific evidence."""
    digest = hashlib.sha256(data).hexdigest()
    stored_map = json.dumps(mapping, sort_keys=True)
    existing = db.execute("SELECT rows,column_map,content FROM uploads WHERE sha256=?", (digest,)).fetchone()
    if existing and existing["column_map"] != stored_map:
        raise ValueError("This file was already interpreted with a different column map or equipment profile")
    if existing and existing["content"] != data:
        raise ValueError("Stored ATC source failed integrity check")
    if not existing:
        db.execute(
            "INSERT INTO uploads VALUES (?,?,?,?,?,?)",
            (digest, source_name, datetime.now(timezone.utc).isoformat(), 0, stored_map, data),
        )
    links = set()
    classes = {row[0] for row in db.execute("SELECT DISTINCT vehicle_class FROM observations")}
    rows = 0
    for record in records:
        rows += 1
        links.add(record[0])
        classes.add(record[3])
        if len(classes) > 128:
            raise ValueError("At most 128 distinct tube class codes are supported per project")
        if not existing:
            try:
                db.execute("INSERT INTO observations VALUES (?,?,?,?,?,?)", (*record, digest))
            except sqlite3.IntegrityError:
                raise ValueError(
                    f"Duplicate link, direction, quarter and vehicle class at observation {rows}"
                ) from None
    if not rows:
        raise ValueError("ATC file contains no observations")
    if not existing:
        db.execute("UPDATE uploads SET rows=? WHERE sha256=?", (rows, digest))
    elif existing["rows"] != rows:
        raise ValueError("Stored ATC row count failed integrity check")
    return dict(sha256=digest, rows=rows, links=sorted(links), duplicate=existing is not None)


def observations(db):
    if db is not None:
        for row in db.execute(
            "SELECT link_id,start_local,direction,vehicle_class,count FROM observations ORDER BY 1,2,3,4"
        ):
            yield dict(row)


def atc_rows(home: Path):
    with snapshot(home) as db:
        yield from observations(db)


def atc_status(home: Path):
    with snapshot(home) as db:
        if db is None:
            return dict(rows=0, links=[], files=[])
        files = [
            dict(row)
            for row in db.execute(
                "SELECT sha256,source_name,rows,imported_at FROM uploads ORDER BY imported_at"
            )
        ]
        links = [r[0] for r in db.execute("SELECT DISTINCT link_id FROM observations ORDER BY 1")]
        return dict(rows=sum(f["rows"] for f in files), links=links, files=files)
