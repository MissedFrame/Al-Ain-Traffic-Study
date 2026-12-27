"""Offline backfill of declared UTC clips inside confirmed gaps between recording epochs.

No network access, media mutation or changes to existing epoch, gap or segment rows.
One staged clip gets one new epoch so a track can never bridge an unobserved outage.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
from tempfile import NamedTemporaryFile
from uuid import NAMESPACE_URL, uuid5

from dataset_tools.paths import _absolute_path_without_reparse, safe_file
from .field_media_archive import _index, _name, _probe, _regular, _segment, utc
from .field_recorder import _camera
from .field_store import FieldStore, field_home, load_config
from .study_recorder import _lock


ROOT = Path(__file__).resolve().parents[3]
PROBE = ROOT / ".toolchain/ffmpeg/bin/ffprobe.exe"
_OUTAGES = {
    "timeout",
    "disconnected",
    "interrupted",
    "storage_full",
    "media_validation_failed",
    "media_validation_timeout",
    "relay_unavailable",
}


def _time(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|\+00:00)", value
    ):
        raise ValueError("Each clip requires an explicit ISO UTC timestamp")
    return datetime.fromisoformat(value).astimezone(timezone.utc)


def _keys(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("Duplicate JSON key")
    return result


def _local(path):
    path = Path(path).absolute()
    if str(path).startswith(("\\\\", "//")):
        raise ValueError("Use a local field directory")
    return path


@contextmanager
def _catalog(home, camera_id, apply):
    camera_id = _camera(camera_id)
    home = _absolute_path_without_reparse(_local(home))
    with _lock(home):
        config = load_config(home)
        if camera_id not in {s.camera_id for s in config.cameras}:
            raise ValueError("Unknown field camera")
        store = FieldStore(home)
        if store.path.exists():
            with store.db() as service:
                previous = service.execute("SELECT config,updated FROM service WHERE id=1").fetchone()
                if not previous or not config.matches_catalog(
                    previous["config"], offline=previous["updated"] == 0
                ):
                    raise ValueError("Field configuration differs from the last service run")
        from .field_store import camera_identity

        spec = next(s for s in config.cameras if s.camera_id == camera_id)
        directory = _absolute_path_without_reparse(config.archive_root(home) / camera_id)
        with _lock(directory):
            uri = _index(directory).as_uri() + ("?mode=rw" if apply else "?mode=ro")
            with closing(sqlite3.connect(uri, uri=True)) as db:
                if not db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='archive_identity'"
                ).fetchone() or db.execute(
                    "SELECT camera_identity FROM archive_identity WHERE id=1"
                ).fetchone() != (camera_identity(spec),):
                    raise ValueError(
                        "Archive identity missing or changed. Verify with the field service first."
                    )
                if db.execute("SELECT 1 FROM epochs WHERE closed IS NULL LIMIT 1").fetchone():
                    raise ValueError("Reconcile interrupted captures with the field service first")
                yield db, directory, config.reserve_gib * 1024**3


def _timeline(db, staged):
    """Bound outages with the last and first actual media times, ignoring empty retries."""
    outages = {
        r[0] for r in db.execute("SELECT epoch,reason FROM gaps WHERE sequence=-1") if r[1] in _OUTAGES
    }
    occupied, existing = {}, {}
    for epoch, start, duration, sha in db.execute("SELECT epoch,started,duration,sha256 FROM segments"):
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("Invalid duration in the recording catalog")
        start = _time(start)
        end = start + timedelta(seconds=duration)
        left, right = occupied.get(epoch, (start, end))
        occupied[epoch] = min(left, start), max(right, end)
        if sha in staged:
            if sha in existing:
                raise ValueError("Ambiguous existing clip identity")
            existing[sha] = epoch
    windows = []
    prior = None
    for epoch, reason, shift_id in db.execute("SELECT id,reason,shift_id FROM epochs ORDER BY rowid"):
        if reason == "backfill":
            continue
        # A stop while reconnecting can leave a disconnected epoch as the
        # final record. Never authorize backfill into another shift, or infer
        # shift continuity for legacy media that predates shift IDs.
        if not shift_id or (prior and prior[2] != shift_id):
            prior = None
        if epoch in occupied:
            start, end = occupied[epoch]
            if prior and prior[1] < start:
                windows.append((prior[1], start, prior[0], epoch))
            prior = (epoch, end, shift_id) if shift_id and epoch in outages else None
        elif reason not in _OUTAGES:
            prior = None  # Never span an intentional stop.
    return windows, occupied, existing


def list_gaps(home, camera_id):
    with _catalog(home, camera_id, False) as (db, _, _):
        windows, _, _ = _timeline(db, ())
        recovered = defaultdict(list)
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='field_backfills'").fetchone():
            for before, after, epoch in db.execute(
                "SELECT previous_epoch,next_epoch,epoch FROM field_backfills"
            ):
                recovered[before, after].append(epoch)
        return [
            dict(
                previous_epoch=before,
                next_epoch=after,
                start=start.isoformat(),
                end=end.isoformat(),
                backfill_epochs=recovered[before, after],
            )
            for start, end, before, after in windows
        ]


def _digest(path):
    before = _regular(path)
    if not 0 < before.st_size <= 2 * 1024**3:
        raise ValueError("Expected a nonempty clip no larger than 2 GiB")
    with path.open("rb") as source:
        if not os.path.samestat(before, os.fstat(source.fileno())):
            raise ValueError("Clip changed during inspection")
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    after = _regular(path)
    if (
        not os.path.samestat(before, after)
        or before.st_size != after.st_size
        or before.st_mtime_ns != after.st_mtime_ns
    ):
        raise ValueError("Clip changed during inspection")
    return digest


def _confirm_copy(path, clip, ffprobe):
    before = _regular(path)
    if _digest(path) != clip["sha256"] or _probe(str(ffprobe), path) != (clip["duration_seconds"], False):
        raise ValueError("Recovery media changed during copy or verification")
    after = _regular(path)
    if (
        not os.path.samestat(before, after)
        or before.st_size != after.st_size
        or before.st_mtime_ns != after.st_mtime_ns
    ):
        raise ValueError("Recovery media changed during verification")
    return after


def _publish(directory, clip, source, ffprobe):
    # Deterministic destination lets a retry re-adopt a verified copy left
    # between rename and SQLite commit. Never overwrite an existing file.
    folder = directory / clip["epoch"]
    folder.mkdir(exist_ok=True)
    final = _absolute_path_without_reparse(folder) / _name(0)
    if not os.path.lexists(final):
        with NamedTemporaryFile(dir=folder, suffix=".part", delete_on_close=False) as staged:
            with source.open("rb") as stream:
                shutil.copyfileobj(stream, staged)
            staged.flush()
            os.fsync(staged.fileno())
            staged.close()
            info = _confirm_copy(Path(staged.name), clip, ffprobe)
            # Publish from a separate same-volume file to prevent partial reads.
            if os.path.lexists(final):
                raise ValueError("Conflicting recovery destination")
            Path(staged.name).rename(final)
            if not os.path.samestat(info, _regular(final)):
                raise ValueError("Recovery media changed during publication")
            return info
    return _confirm_copy(final, clip, ffprobe)


def _import(db, directory, camera_id, clips, fingerprint, ffprobe):
    db.execute("PRAGMA synchronous=FULL")
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS field_backfills(
            epoch TEXT PRIMARY KEY, camera_id TEXT NOT NULL, previous_epoch TEXT NOT NULL,
            next_epoch TEXT NOT NULL, started TEXT NOT NULL, ended TEXT NOT NULL,
            sha256 TEXT UNIQUE NOT NULL, manifest_sha256 TEXT NOT NULL, imported TEXT NOT NULL)""")
        for row, path in clips:
            if row["existing"]:
                continue
            info = _publish(directory, row, path, ffprobe)
            now = utc()
            db.execute(
                "INSERT INTO epochs(id,opened,origin,closed,reason,shift_id) VALUES(?,?,?,?,'backfill',?)",
                (row["epoch"], now, row["started_at"], now, row["shift_id"]),
            )
            db.execute(
                """INSERT INTO segments(epoch,sequence,duration,started,sha256,size,modified)
                        VALUES(?,0,?,?,?,?,?)""",
                (
                    row["epoch"],
                    row["duration_seconds"],
                    row["started_at"],
                    row["sha256"],
                    info.st_size,
                    info.st_mtime_ns,
                ),
            )
            db.execute(
                "INSERT INTO field_backfills VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    row["epoch"],
                    camera_id,
                    row["previous_epoch"],
                    row["next_epoch"],
                    row["started_at"],
                    row["ended_at"],
                    row["sha256"],
                    fingerprint,
                    now,
                ),
            )


def backfill(home, manifest, *, apply=False, ffprobe=PROBE):
    path = _local(manifest)
    path = safe_file(path.parent, path.name)
    if _regular(path).st_size > 1024**2:
        raise ValueError("Expected at most 1 MiB of manifest metadata")
    raw = path.read_bytes()
    doc = json.loads(raw, object_pairs_hook=_keys)
    if (
        type(doc) is not dict
        or set(doc) != {"schema_version", "camera_id", "clips"}
        or type(doc["schema_version"]) is not int
        or doc["schema_version"] != 1
        or not isinstance(doc["clips"], list)
        or not doc["clips"]
        or type(apply) is not bool
    ):
        raise ValueError("Expected a version 1 local field recovery manifest")
    camera_id = _camera(doc["camera_id"])
    staged = {}
    for item in doc["clips"]:
        if type(item) is not dict or set(item) != {"file", "sha256", "started_at"}:
            raise ValueError("Expected file, sha256 and started_at for each clip")
        sha = item["sha256"]
        if not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{64}", sha) or sha in staged:
            raise ValueError("Repeated or invalid clip SHA-256")
        staged[sha] = (_time(item["started_at"]), safe_file(path.parent, item["file"]))
    with _catalog(home, camera_id, apply) as (db, directory, reserve):
        windows, occupied, existing = _timeline(db, staged)
        clips, additional = [], 0
        for sha, (start, source) in sorted(staged.items(), key=lambda entry: entry[1][0]):
            if (
                source.is_relative_to(directory.parent)
                or source.suffix.lower() != ".mp4"
                or _digest(source) != sha
            ):
                raise ValueError("Expected a staged MP4 outside the archive with matching SHA-256")
            duration, discontinuity = _probe(str(ffprobe), source)
            if discontinuity or not 0 < duration <= 86400:
                raise ValueError("Staged clip contains discontinuities or unsupported duration")
            end = start + timedelta(seconds=duration)
            matches = [(a, b) for left, right, a, b in windows if left <= start < end <= right]
            if len(matches) != 1:
                raise ValueError("Clip must fit entirely inside one recorded outage")
            previous, following = matches[0]
            shift_id = db.execute("SELECT shift_id FROM epochs WHERE id=?", (previous,)).fetchone()[0]
            epoch = str(uuid5(NAMESPACE_URL, f"alain-field-backfill/{camera_id}/{start.isoformat()}/{sha}"))
            if sha in existing:
                marker = db.execute("SELECT reason FROM epochs WHERE id=?", (epoch,)).fetchone()
                if existing[sha] != epoch or marker != ("backfill",) or occupied[epoch] != (start, end):
                    raise ValueError("Clip digest already belongs to other recording evidence")
                provenance = db.execute(
                    """SELECT camera_id, previous_epoch, next_epoch, started, ended, sha256
                                           FROM field_backfills WHERE epoch=?""",
                    (epoch,),
                ).fetchone()
                if provenance != (camera_id, previous, following, start.isoformat(), end.isoformat(), sha):
                    raise ValueError("Previous recovery provenance differs from this request")
                saved = db.execute("SELECT * FROM segments WHERE epoch=? AND sequence=0", (epoch,)).fetchone()
                if not saved or _digest(Path(_segment(directory, saved)["path"])) != sha:
                    raise ValueError("Previous recovery media changed")
            else:
                if any(start < right and end > left for left, right in occupied.values()):
                    raise ValueError("Recovery clip overlaps other evidence")
                occupied[epoch] = start, end
                additional += _regular(source).st_size
            clips.append(
                (
                    dict(
                        epoch=epoch,
                        started_at=start.isoformat(),
                        ended_at=end.isoformat(),
                        duration_seconds=duration,
                        previous_epoch=previous,
                        shift_id=shift_id,
                        next_epoch=following,
                        sha256=sha,
                        existing=sha in existing,
                    ),
                    source,
                )
            )
        if additional and shutil.disk_usage(directory).free < additional + reserve:
            raise ValueError("Insufficient free space above the configured field reserve")
        if apply and additional:
            _import(db, directory, camera_id, clips, hashlib.sha256(raw).hexdigest(), ffprobe)
        return dict(
            camera_id=camera_id,
            mode="apply" if apply else "preview",
            additional_bytes=additional,
            origin="operator_declared_utc",
            clips=[row for row, _ in clips],
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument(
        "--gaps", metavar="CAMERA", help="List possible recovery intervals for cam01 through cam22"
    )
    action.add_argument("--manifest", type=Path, help="Preview one local manifest of staged recordings")
    parser.add_argument(
        "--apply", action="store_true", help="Copy verified clips and commit isolated recovery epochs"
    )
    args = parser.parse_args(argv)
    if args.gaps and args.apply:
        parser.error("--apply requires --manifest")
    try:
        home = field_home(ROOT)
        result = list_gaps(home, args.gaps) if args.gaps else backfill(home, args.manifest, apply=args.apply)
        print(json.dumps(result, indent=2, allow_nan=False))
        return 0
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError, OverflowError) as exc:
        print(f"Field recovery refused. {exc}", file=sys.stderr)
        return 1
