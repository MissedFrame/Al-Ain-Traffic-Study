"""Durable per-camera index for closed MP4s. An FFmpeg process owns one epoch."""

from __future__ import annotations

from contextlib import closing
import csv
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import subprocess
from uuid import UUID, uuid4

from dataset_tools.paths import _absolute_path_without_reparse


def utc():
    return datetime.now(timezone.utc).isoformat()


def _regular(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400 or info.st_nlink != 1:
        raise ValueError("Unsafe field recording file")
    return info


def _index(directory):
    path = _absolute_path_without_reparse(directory) / "archive.sqlite3"
    for suffix in ("", "-journal", "-wal", "-shm"):
        item = path.with_name(path.name + suffix)
        if os.path.lexists(item):
            _regular(item)
    return path


def _folder(directory, epoch):
    if str(UUID(epoch)) != epoch:
        raise ValueError("Invalid recording epoch")
    return _absolute_path_without_reparse(directory / epoch)


def _name(sequence):
    return f"segment-{sequence:09d}.mp4"


def _segment(directory, row):
    epoch, sequence, duration, started, digest, size, modified = row
    path = _folder(directory, epoch) / _name(sequence)
    info = _regular(path)
    if (info.st_size, info.st_mtime_ns) != (size, modified):
        raise ValueError("Closed field recording changed")
    return dict(
        path=str(path),
        epoch=epoch,
        sequence=sequence,
        duration_seconds=duration,
        started_at=started,
        sha256=digest,
    )


def _shift_column(db):
    # Old catalogs are also read by the offline verifier, without first opening a writer.
    return "e.shift_id" if "shift_id" in {r[1] for r in db.execute("PRAGMA table_info(epochs)")} else "NULL"


def _metadata(directory, *, backfills):
    if not (directory / "archive.sqlite3").is_file():
        return
    with closing(sqlite3.connect(_index(directory).as_uri() + "?mode=ro", uri=True)) as db:
        table = "field_backfills" if backfills else "gaps"
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            return
        db.row_factory = sqlite3.Row
        fields = _shift_column(db)
        ceiling = db.execute(f"SELECT coalesce(max(rowid),0) FROM {table}").fetchone()[0]
        last = 0
        while last < ceiling:
            page = db.execute(
                f"SELECT t.rowid AS ordinal,t.*,{fields} AS shift_id FROM {table} t "
                "JOIN epochs e ON e.id=t.epoch WHERE t.rowid>? AND t.rowid<=? ORDER BY t.rowid LIMIT 128",
                (last, ceiling),
            ).fetchall()
            if not page:
                break
            for row in page:
                item = dict(row)
                last = item.pop("ordinal")
                yield item


def iter_gaps(directory):
    """Read observed gaps, including those without a bounded recoverable interval."""
    yield from _metadata(directory, backfills=False)


def iter_backfills(directory):
    """Read operator-declared recovery provenance, excluding source paths."""
    yield from _metadata(directory, backfills=True)


def sealed_preview(directory, epoch, sequence, digest):
    """Resolve one sealed recording through the recorder's index, never a supplied path."""
    with closing(sqlite3.connect(_index(directory).as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        row = db.execute(
            "SELECT * FROM segments WHERE epoch=? AND sequence=? AND sha256=?",
            (epoch, sequence, digest),
        ).fetchone()
    if not row:
        raise ValueError("No matching sealed recording")
    return _segment(directory, row)["path"]


def iter_segments(directory, *, after=0):
    """Walk a stable snapshot. No filesystem glob or open write transaction."""
    if not (directory / "archive.sqlite3").is_file():
        return
    with closing(sqlite3.connect(_index(directory).as_uri() + "?mode=ro", uri=True)) as db:
        last = after
        shift = _shift_column(db)
        ceiling = db.execute("SELECT coalesce(max(rowid),0) FROM segments").fetchone()[0]
        while last < ceiling:
            page = db.execute(
                f"SELECT s.rowid, {shift}, EXISTS (SELECT 1 FROM gaps g WHERE g.epoch=s.epoch "
                "AND g.sequence=s.sequence), EXISTS (SELECT 1 FROM gaps g WHERE g.epoch=s.epoch "
                "AND g.sequence=s.sequence AND g.reason='source_pts_discontinuity'), "
                "s.* FROM segments s JOIN epochs e ON e.id=s.epoch "
                "WHERE s.rowid>? AND s.rowid<=? ORDER BY s.rowid LIMIT 128",
                (last, ceiling),
            ).fetchall()
            if not page:
                break
            for last, shift_id, broken, pts_issue, *row in page:
                yield dict(
                    _segment(directory, row),
                    archive_id=last,
                    shift_id=shift_id,
                    discontinuity=bool(broken),
                    source_pts_discontinuity=bool(pts_issue),
                )


class _DamagedVideo(ValueError):
    """A closed clip demuxed, but one or more pictures failed decoding."""


def inspect_h264(ffprobe, path, *, decode=True, timeout=10):
    """Return the video stream, duration, presentation times and decoder damage flag."""
    # Demux and decode in one bounded pass. Packet counts alone miss damaged
    # slices that the decoder conceals. No pixels are sent back to the owner.
    decoder = ["-count_frames", "-threads", "1", "-skip_loop_filter", "all"] if decode else []
    result = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-protocol_whitelist",
            "file,pipe",
            "-f",
            "mov",
            "-enable_drefs",
            "0",
            "-use_absolute_path",
            "0",
            "-read_intervals",
            "%+#60001",
            *decoder,
            "-show_entries",
            "stream=codec_name,codec_type,width,height,duration,nb_frames,nb_read_frames:"
            "packet=flags,pts_time:format=duration",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode or (not decode and result.stderr.strip()):
        raise ValueError("Unreadable field recording")
    try:
        data = json.loads(result.stdout)
        (stream,) = data["streams"]
        packets = data["packets"]
        duration = float(stream.get("duration") or data["format"]["duration"])
        pts = sorted(float(p["pts_time"]) for p in packets)
        if (
            stream["codec_type"] != "video"
            or stream["codec_name"] != "h264"
            or min(stream["width"], stream["height"]) <= 0
            or not math.isfinite(duration)
            or duration <= 0
            or not 1 <= len(pts) <= 60_000
            or "K" not in packets[0]["flags"]
            or int(stream.get("nb_frames", len(pts))) != len(pts)
            or any(not math.isfinite(t) for t in pts)
        ):
            raise ValueError("Expected a complete H.264 field segment")
        damaged = decode and (
            bool(result.stderr.strip())
            or str(stream.get("nb_read_frames")) != str(len(pts))
            or any("C" in p["flags"] for p in packets)
        )
        return stream, duration, pts, damaged
    except (KeyError, TypeError, IndexError, OverflowError) as exc:
        raise ValueError("Incomplete segment index") from exc


def _probe(ffprobe, path, *, capture_sequence=None):
    """Check H.264 indexing and, on capture, decode every picture before admission."""
    # Eight full minute-long 1080p clips can close together. Under load the
    # mandatory single-thread full decode can exceed the short index timeout.
    decode = capture_sequence is not None
    _, duration, pts, damaged = inspect_h264(ffprobe, path, decode=decode, timeout=30 if decode else 10)
    if damaged:
        raise _DamagedVideo("H.264 picture validation failed")
    # RTSP startup can place the first IDR and the next frame one 90 kHz
    # tick apart. Accept only that initial pair. Repeated compressed
    # timestamps, later repairs and actual gaps remain visible.
    initial = capture_sequence == 0
    discontinuity = any(
        b - a > 1 or (b - a < 0.001 and not (initial and i == 0 and a == 0 and 0.000010 <= b <= 0.000012))
        for i, (a, b) in enumerate(zip(pts, pts[1:]))
    )
    if capture_sequence is None:
        return duration, discontinuity
    # The CSV starts the first file at zero even if FFmpeg waited for an IDR.
    lead = max(0.0, pts[0]) if initial else 0.0
    return duration, discontinuity, lead


class Archive:
    """Single writer under the camera owner lock. Publish only after durable closure."""

    def __init__(self, directory, ffprobe, notify, *, identity=None, prior=None, on_commit=None):
        self.directory = directory
        self.ffprobe = ffprobe
        self.notify = notify
        self.on_commit = on_commit
        self.identity = identity
        self.prior = prior

    def _bind_camera(self):
        """Legacy adoption requires a matching receipt from this camera's verified home."""
        if self.identity is None:
            return
        row = self.db.execute("SELECT camera_identity FROM archive_identity WHERE id=1").fetchone()
        if row:
            if row[0] != self.identity:
                raise ValueError("Camera or line differs from the archive identity")
            return
        if self.db.execute("SELECT 1 FROM epochs LIMIT 1").fetchone():
            if (
                not self.prior
                or not self.db.execute(
                    "SELECT 1 FROM segments WHERE epoch=? AND sequence=? AND sha256=?", self.prior
                ).fetchone()
            ):
                raise ValueError("Existing archive lacks verified camera ownership")
        with self.db:
            self.db.execute("INSERT INTO archive_identity VALUES(1,?)", (self.identity,))

    def __enter__(self):
        self.db = sqlite3.connect(_index(self.directory), timeout=3)
        try:
            self.db.executescript("""
                PRAGMA synchronous=FULL;
                CREATE TABLE IF NOT EXISTS epochs (
                    id TEXT PRIMARY KEY, opened TEXT NOT NULL, origin TEXT, closed TEXT, reason TEXT, shift_id TEXT);
                CREATE TABLE IF NOT EXISTS archive_identity (
                    id INTEGER PRIMARY KEY CHECK(id=1), camera_identity TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS segments (
                    epoch TEXT, sequence INTEGER, duration REAL, started TEXT, sha256 TEXT,
                    size INTEGER, modified INTEGER, PRIMARY KEY(epoch,sequence));
                CREATE TABLE IF NOT EXISTS gaps (
                    epoch TEXT, sequence INTEGER, reason TEXT, observed TEXT,
                    PRIMARY KEY(epoch,sequence,reason));
            """)
            self._bind_camera()
            if "shift_id" not in {row[1] for row in self.db.execute("PRAGMA table_info(epochs)")}:
                self.db.execute("ALTER TABLE epochs ADD COLUMN shift_id TEXT")
            self.count, self.size, self.latest = self.db.execute(
                "SELECT count(*),coalesce(sum(size),0),max(started) FROM segments"
            ).fetchone()
            self.gaps = self.db.execute("SELECT count(*) FROM gaps").fetchone()[0]
            return self
        except BaseException:
            self.db.close()
            raise

    def __exit__(self, *args):
        self.db.close()

    def begin(self, shift_id=None):
        self.epoch = str(uuid4())
        opened = utc()
        with self.db:
            self.db.execute(
                "INSERT INTO epochs(id,opened,shift_id) VALUES(?,?,?)", (self.epoch, opened, shift_id)
            )
        (self.directory / self.epoch).mkdir()
        self._resume(self.epoch, opened, None, shift_id)
        return self.folder

    def _resume(self, epoch, opened, origin, shift_id):
        self.epoch = epoch
        self.shift_id = shift_id
        self.folder = _folder(self.directory, epoch)
        self.opened = opened
        self.origin = origin
        self.cursor = self.next_sequence = 0
        self.end = 0.0

    def anchor(self, start):
        if self.origin is None:
            self.origin = max(self.opened, start)
            with self.db:
                self.db.execute("UPDATE epochs SET origin=? WHERE id=?", (self.origin, self.epoch))

    def gap(self, sequence, reason):
        with self.db:
            self.gaps += self.db.execute(
                "INSERT OR IGNORE INTO gaps VALUES(?,?,?,?)", (self.epoch, sequence, reason, utc())
            ).rowcount

    def _publish(self, sequence, offset):
        name = _name(sequence)
        partial, final = self.folder / (name + ".part"), self.folder / name
        saved = self.db.execute(
            "SELECT * FROM segments WHERE epoch=? AND sequence=?", (self.epoch, sequence)
        ).fetchone()
        if saved:
            _segment(self.directory, saved)
            lead = 0.0
            if sequence == 0 and self.origin:
                lead = max(
                    0.0,
                    (datetime.fromisoformat(saved[3]) - datetime.fromisoformat(self.origin)).total_seconds()
                    - offset,
                )
            return saved[2] + lead
        # Recovery may find a verified file renamed just before a crash, while
        # the SQLite commit was still pending. An ambiguous pair fails closed.
        if os.path.lexists(partial) and os.path.lexists(final):
            raise ValueError("Conflicting field media files")
        path = partial if os.path.lexists(partial) else final
        info = _regular(path)
        if not 0 < info.st_size <= 2 * 1024**3:
            raise ValueError("Invalid segment size")
        duration, discontinuity, lead = _probe(self.ffprobe, path, capture_sequence=sequence)
        with path.open("r+b") as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                raise ValueError("Recording was replaced during verification")
            os.fsync(stream.fileno())
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        after = _regular(path)
        if (
            not os.path.samestat(info, after)
            or info.st_size != after.st_size
            or info.st_mtime_ns != after.st_mtime_ns
        ):
            raise ValueError("Segment changed during verification")
        if path != final:
            partial.rename(final)
        self.anchor(self.opened)
        started = (datetime.fromisoformat(self.origin) + timedelta(seconds=offset + lead)).isoformat()
        row = (self.epoch, sequence, duration, started, digest, info.st_size, info.st_mtime_ns)
        segment = _segment(self.directory, row)
        if discontinuity:
            self.gap(sequence, "source_pts_discontinuity")
        with self.db:
            archive_id = self.db.execute("INSERT INTO segments VALUES(?,?,?,?,?,?,?)", row).lastrowid
        broken = self.db.execute(
            "SELECT 1 FROM gaps WHERE epoch=? AND sequence=? LIMIT 1", (self.epoch, sequence)
        ).fetchone()
        segment.update(
            archive_id=archive_id,
            shift_id=self.shift_id,
            discontinuity=bool(broken),
            source_pts_discontinuity=discontinuity,
        )
        self.count += 1
        self.size += info.st_size
        self.latest = started
        # A busy collect() can publish many segments before returning. Keep the
        # camera snapshot in step with each durable commit, including catch-up.
        if self.on_commit is not None:
            self.on_commit(self)
        self.notify(segment)
        return duration + lead

    def _accept(self, sequence, offset, final, *, listed_end=None):
        if sequence < self.next_sequence:
            return
        if sequence != self.next_sequence:
            self.gap(self.next_sequence, "sequence_gap")
        if self.next_sequence and abs(offset - self.end) > 0.25:
            self.gap(sequence, "timeline_discontinuity")
        try:
            duration = self._publish(sequence, offset)
        except _DamagedVideo:
            # Keep the original .part in place and the RTSP reader running.
            # The missing sequence forces the next valid clip into a new
            # tracking session. Avoid counting the same loss as a clock gap.
            self.gap(sequence, "h264_decode_error")
            duration = listed_end - offset if listed_end is not None else 0.0
        except (FileNotFoundError, ValueError, subprocess.TimeoutExpired):
            if not final:
                # Recheck after the child exits. Never admit an incomplete MP4.
                raise
            self.gap(sequence, "missing_or_invalid_media")
            duration = 0.0
        self.next_sequence = sequence + 1
        self.end = offset + duration

    def collect(self, *, final=False):
        """FFmpeg appends complete CSV rows on segment close, in sequence order."""
        listing = self.folder / "segments.csv"
        if not os.path.lexists(listing):
            return
        _regular(listing)
        with listing.open("rb") as stream:
            stream.seek(self.cursor)
            while line := stream.readline(1024):
                if not line.endswith(b"\n"):
                    if len(line) == 1024 or final:
                        self.gap(self.next_sequence, "interrupted_segment_index")
                    break
                try:
                    name, start, end = next(csv.reader([line.decode("ascii")]))
                    match = re.fullmatch(r"segment-(\d{9})\.mp4\.part", name)
                    offset, stop = float(start), float(end)
                    if not match or not 0 <= offset <= stop < 1e9:
                        raise ValueError("Invalid segment entry")
                except (csv.Error, StopIteration, ValueError):
                    self.gap(self.next_sequence, "invalid_segment_index")
                else:
                    sequence = int(match[1])
                    try:
                        self._accept(sequence, offset, final, listed_end=stop)
                    except (FileNotFoundError, PermissionError):
                        if final:
                            raise
                        # Windows may still hold the previous MP4 for a moment.
                        break
                self.cursor = stream.tell()

    def finish(self, reason):
        """Only after child exit. Preserve invalid partial files for inspection."""
        self.collect(final=True)
        for path in sorted(self.folder.glob("segment-*.mp4*")):
            match = re.fullmatch(r"segment-(\d{9})\.mp4(?:\.part)?", path.name)
            if match and (seq := int(match[1])) >= self.next_sequence:
                self.gap(seq, "unlisted_tail")
                self._accept(seq, self.end, True)
        if reason != "stopped":
            self.gap(-1, reason)
        with self.db:
            self.db.execute("UPDATE epochs SET closed=?,reason=? WHERE id=?", (utc(), reason, self.epoch))

    def recover(self):
        rows = self.db.execute(
            "SELECT id,opened,origin,shift_id FROM epochs WHERE closed IS NULL ORDER BY rowid"
        ).fetchall()
        for epoch, opened, origin, shift_id in rows:
            if str(UUID(epoch)) != epoch:
                raise ValueError("Invalid recording epoch")
            # The database insert can have committed immediately before mkdir.
            (self.directory / epoch).mkdir(exist_ok=True)
            self._resume(epoch, opened, origin, shift_id)
            self.finish("interrupted")
