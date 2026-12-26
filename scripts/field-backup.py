"""Local offline backup of configured field catalogs and every sealed segment.

A snapshot includes camera credentials. Use a trusted private local volume.
The SHA-256 manifest detects accidental corruption. It is not a signature.
"""

from __future__ import annotations

import argparse
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "backend/src")]

from scripts.study_backup import BackupError, fresh, plain, private_directory, require, safe_name, signature
from dataset_tools.paths import _absolute_path_without_reparse
from traffic_api.field_media_archive import _index, _name, _regular, iter_segments
from traffic_api.field_profile import CAMERA_IDS
from traffic_api.field_store import FieldConfig, binding, camera_identity, field_home, load_config
from traffic_api.hsr_project import MAX_PLAN_BYTES, Project
from traffic_api.study_recorder import _lock
from traffic_api.field_workload import transfer, WorkloadBusy

FORMAT = "al-ain-field-v1"
CHANGED = "A file changed or failed SHA-256 verification."
INVALID = "Field catalog and sealed evidence do not agree. Reconcile the stopped field service first."
MANIFEST = "manifest.json"
REVIEW = "reviews.sqlite3"
TMC = "tmc.sqlite3"
DB = "field.sqlite3"
CONFIG = "cameras.json"
PLAN = "hsr.json"
TUBE = "hsr-atc.sqlite3"


def local(path):
    path = Path(path)
    require(
        path.is_absolute() and not str(path).startswith(("\\\\", "//")) and ".." not in path.parts,
        "Use absolute local paths without redirection.",
    )
    return path


def directory(path):
    return _absolute_path_without_reparse(local(path))


@contextmanager
def stage(destination, *sources):
    target = fresh(local(destination))
    require(not any(target.is_relative_to(root) for root in sources), "Choose a separate destination.")
    # Only publish a completely read-back tree. A failed copy cannot replace
    # an existing directory or leave a half-restored field home in service.
    with TemporaryDirectory(dir=target.parent, prefix=".field-stage-") as scratch:
        tree = Path(scratch) / "private"
        private_directory(tree)
        yield tree, target
        fresh(target)
        tree.rename(target)


def reserve(tree, size, floor_gib=2):
    require(
        shutil.disk_usage(tree).free >= size + floor_gib * 1024**3,
        f"Insufficient destination space including {floor_gib} GiB safety reserve.",
    )


def stamp(path):
    return signature(_regular(path))


def digest(path):
    before = stamp(path)
    with path.open("rb") as f:
        require(signature(os.fstat(f.fileno())) == before, CHANGED)
        checksum = hashlib.file_digest(f, "sha256").hexdigest()
    require(stamp(path) == before, CHANGED)
    return dict(size=before[2], modified_ns=before[3], sha256=checksum)


def copy(source, target):
    before = stamp(source)
    target.parent.mkdir(exist_ok=True, parents=True)
    with source.open("rb") as inp, target.open("xb") as out:
        require(signature(os.fstat(inp.fileno())) == before, CHANGED)
        shutil.copyfileobj(inp, out, 1024 * 1024)
        out.flush()
        os.fsync(out.fileno())
    require(stamp(source) == before, CHANGED)
    os.utime(target, ns=(before[3], before[3]))


def sqlite_stamp(path):
    for suffix in ("-wal", "-shm", "-journal"):
        side = Path(str(path) + suffix)
        if os.path.lexists(side):
            _regular(side)
    return stamp(path)


def database(source, target):
    sqlite_stamp(source)
    target.parent.mkdir(exist_ok=True, parents=True)
    with (
        closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db,
        closing(sqlite3.connect(target)) as out,
    ):
        db.execute("PRAGMA trusted_schema=OFF")
        db.backup(out)
        # The snapshot is self-contained, including committed WAL changes.
        out.execute("PRAGMA journal_mode=DELETE")


@contextmanager
def immutable(path):
    _regular(path)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        require(db.execute("PRAGMA quick_check").fetchall() == [("ok",)], INVALID)
        db.row_factory = sqlite3.Row
        yield db


def regular_tree(root):
    for item in root.iterdir():
        plain(item)
        if item.is_dir():
            yield from regular_tree(item)
        else:
            _regular(item)
            yield item


def survey_databases(home):
    """The current plan may be replaced between campaigns. Retain all private tube stores."""
    databases = {}
    surveys = home / "surveys"
    if not os.path.lexists(surveys):
        return databases
    for root in directory(surveys).iterdir():
        plain(root)
        if not root.is_dir() or not os.path.lexists(root / "tubes"):
            continue
        path = directory(root / "tubes") / TUBE
        if os.path.lexists(path):
            require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,47}", root.name), INVALID)
            databases[safe_name(path.relative_to(home).as_posix())] = path
    return databases


def check_tubes(path):
    with immutable(path) as db:
        # An aborted first upload can leave a clean, uninitialized SQLite file.
        if not db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
            return 0
        require(not db.execute("PRAGMA foreign_key_check").fetchone(), INVALID)
        counts = dict(db.execute("SELECT sha256,count(*) FROM observations GROUP BY sha256"))
        rows = 0
        for item in db.execute("SELECT sha256,content,rows FROM uploads"):
            key = item["sha256"]
            require(hashlib.sha256(item["content"]).hexdigest() == key, CHANGED)
            require(counts.pop(key, None) == item["rows"], INVALID)
            rows += item["rows"]
        require(not counts, INVALID)
        return rows


def catalogs(tree, files, original):
    """Validate identity, complete media coverage and every database path.
    The original archive path is only compared as text. Never open it on restore.
    """
    config = FieldConfig.model_validate_json((tree / CONFIG).read_text(encoding="utf-8-sig"))
    require(config.archive is None or Path(config.archive) == original, INVALID)
    expected = {DB, CONFIG}
    if PLAN in files:
        expected.add(PLAN)
        require(files[PLAN]["size"] <= MAX_PLAN_BYTES, INVALID)
        Project.model_validate_json((tree / PLAN).read_text(encoding="utf-8-sig"))
    projects = survey_databases(tree)
    expected.update(projects)
    tube_rows = sum(check_tubes(path) for path in projects.values())
    if REVIEW in files:
        expected.add(REVIEW)
        with immutable(tree / REVIEW):
            pass
    if TMC in files:
        expected.add(TMC)
        with immutable(tree / TMC) as db:
            require({"jobs", "events", "history"} <= {
                row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }, INVALID)
    count = delivered = 0
    with immutable(tree / DB) as store:
        service = store.execute("SELECT config,updated FROM service WHERE id=1").fetchone()
        if service:
            # Materialize the commissioned profile before restore rewrites the
            # archive root. Rebinding must not upgrade implicit old defaults.
            config = config.resolve_catalog(service["config"])
        require(
            service and service["updated"] == 0 and config.matches_catalog(service["config"], offline=True),
            INVALID,
        )
        require(
            {r[0] for r in store.execute("SELECT DISTINCT camera FROM segments")}
            <= {s.camera_id for s in config.cameras},
            INVALID,
        )
        for spec in config.cameras:
            cid = spec.camera_id
            receipt = store.execute("SELECT source FROM controls WHERE camera=?", (cid,)).fetchone()
            require(receipt and receipt[0] == binding(spec, original), INVALID)
            prefix = f"recordings/{cid}"
            dbpath = prefix + "/archive.sqlite3"
            expected.add(dbpath)
            with immutable(tree / dbpath) as db:
                identity = db.execute("SELECT camera_identity FROM archive_identity WHERE id=1").fetchone()
                require(identity and identity[0] == camera_identity(spec), INVALID)
                require(
                    not db.execute("SELECT 1 FROM epochs WHERE closed IS NULL LIMIT 1").fetchone(), INVALID
                )
                queued = iter(
                    store.execute("SELECT * FROM segments WHERE camera=? ORDER BY archive_id", (cid,))
                )
                item = next(queued, None)
                # All archive rows are preserved, including committed but not
                # yet delivered segments. Startup reconciliation can deliver them.
                for row in db.execute("""SELECT s.rowid AS ordinal,s.*,e.shift_id FROM segments s
                        LEFT JOIN epochs e ON e.id=s.epoch ORDER BY s.rowid"""):
                    epoch, seq = row["epoch"], row["sequence"]
                    require(str(UUID(epoch)) == epoch and type(seq) is int and seq >= 0, INVALID)
                    name = f"{prefix}/{epoch}/{_name(seq)}"
                    expected.add(name)
                    require(
                        files.get(name)
                        == dict(size=row["size"], modified_ns=row["modified"], sha256=row["sha256"]),
                        INVALID,
                    )
                    count += 1
                    if item is None or item["archive_id"] != row["ordinal"]:
                        continue
                    require(
                        (
                            item["epoch"],
                            item["seq"],
                            item["sha"],
                            item["seconds"],
                            item["started"],
                            item["shift_id"],
                        )
                        == (epoch, seq, row["sha256"], row["duration"], row["started"], row["shift_id"])
                        and json.loads(item["line"]) == spec.line
                        and Path(item["path"]) == original / cid / epoch / _name(seq),
                        INVALID,
                    )
                    delivered += 1
                    item = next(queued, None)
                require(item is None, INVALID)
    require(expected == set(files), INVALID)
    return config, dict(
        cameras=len(config.cameras),
        sealed_segments=count,
        pending_delivery=count - delivered,
        bytes=sum(meta["size"] for meta in files.values()),
        reviews=REVIEW in files,
        hsr_plan=PLAN in files,
        tube_databases=len(projects),
        tube_rows=tube_rows,
    )


@transfer()
def create(home, destination):
    home = directory(home)
    with ExitStack() as stack:

        def lock(root):
            path = root / "owner.lock"
            if os.path.lexists(path):
                _regular(path)
            stack.enter_context(_lock(root))

        lock(home)
        config_stamp = stamp(home / CONFIG)
        plan_stamp = stamp(home / PLAN) if os.path.lexists(home / PLAN) else None
        config = load_config(home)
        archive = directory(config.archive_root(home))
        ids = {spec.camera_id for spec in config.cameras}
        for path in archive.iterdir():
            if path.name in CAMERA_IDS:
                require(path.name in ids, "Archive includes cameras missing from the current configuration.")
        projects = survey_databases(home)
        databases = {DB: home / DB, **projects}
        if os.path.lexists(home / REVIEW):
            databases[REVIEW] = home / REVIEW
        if os.path.lexists(home / TMC):
            databases[TMC] = home / TMC
        for cid in sorted(ids):
            folder = directory(archive / cid)
            lock(folder)
            databases[f"recordings/{cid}/archive.sqlite3"] = _index(folder)
        signatures = {name: sqlite_stamp(path) for name, path in databases.items()}
        # A committed review can still reside only in a WAL. Watch each live
        # connection's data version, without holding a long read transaction.
        watches = {}
        for path in databases.values():
            watcher = stack.enter_context(closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)))
            watches[watcher] = watcher.execute("PRAGMA data_version").fetchone()
        with stage(destination, home, archive) as (tree, _):
            # A snapshot on the recording volume must preserve the configured
            # recording reserve. The main SQLite file can omit committed WAL pages.
            floor = max(2, config.reserve_gib) if tree.stat().st_dev == archive.stat().st_dev else 2
            needed = config_stamp[2] + sum(
                max(signatures[name][2], watcher.execute("PRAGMA page_count").fetchone()[0]
                    * watcher.execute("PRAGMA page_size").fetchone()[0])
                for name, watcher in zip(databases, watches, strict=True)
            )
            if plan_stamp:
                needed += plan_stamp[2]
            for cid in ids:
                with closing(sqlite3.connect(_index(archive / cid).as_uri() + "?mode=ro", uri=True)) as db:
                    require(
                        not db.execute("SELECT 1 FROM epochs WHERE closed IS NULL LIMIT 1").fetchone(),
                        INVALID,
                    )
                    needed += db.execute("SELECT coalesce(sum(size),0) FROM segments").fetchone()[0]
            reserve(tree, needed, floor)
            copy(home / CONFIG, tree / CONFIG)
            files = {CONFIG: digest(tree / CONFIG)}
            require(files[CONFIG] == digest(home / CONFIG), CHANGED)
            if plan_stamp:
                copy(home / PLAN, tree / PLAN)
                files[PLAN] = digest(tree / PLAN)
                require(files[PLAN] == digest(home / PLAN), CHANGED)
            for name, path in databases.items():
                database(path, tree / name)
                files[name] = digest(tree / name)
            for cid in sorted(ids):
                for media in iter_segments(archive / cid):
                    source = Path(media["path"])
                    name = "recordings/" + source.relative_to(archive).as_posix()
                    reserve(tree, stamp(source)[2], floor)
                    copy(source, tree / name)
                    files[name] = digest(tree / name)
                    require(files[name]["sha256"] == media["sha256"], CHANGED)
            _, summary = catalogs(tree, files, archive)
            require(
                stamp(home / CONFIG) == config_stamp
                and (stamp(home / PLAN) if os.path.lexists(home / PLAN) else None) == plan_stamp
                and projects == survey_databases(home)
                and (REVIEW in files) == os.path.lexists(home / REVIEW)
                and (TMC in files) == os.path.lexists(home / TMC)
                and all(sqlite_stamp(path) == signatures[name] for name, path in databases.items())
                and all(
                    db.execute("PRAGMA data_version").fetchone() == version for db, version in watches.items()
                ),
                CHANGED,
            )
            payload = dict(
                format=FORMAT,
                created_utc=datetime.now(timezone.utc).isoformat(),
                source_archive=str(archive),
                files=files,
            )
            with (tree / MANIFEST).open("x", encoding="utf-8") as f:
                json.dump(payload, f, sort_keys=True, separators=(",", ":"))
                f.flush()
                os.fsync(f.fileno())
            summary["manifest_sha256"] = digest(tree / MANIFEST)["sha256"]
            reserve(tree, 0, floor)
    return summary


def inspect(snapshot):
    snapshot = directory(snapshot)
    manifest = snapshot / MANIFEST
    metadata = digest(manifest)
    require(metadata["size"] < 512 * 1024**2, INVALID)
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    require(payload["format"] == FORMAT and isinstance(payload["files"], dict), INVALID)
    files = payload["files"]
    actual = {safe_name(p.relative_to(snapshot).as_posix()) for p in regular_tree(snapshot)}
    require(actual == set(files) | {MANIFEST} and {CONFIG, DB} <= set(files), INVALID)
    for name, item in files.items():
        require(digest(snapshot / name) == item, CHANGED)
    config, summary = catalogs(snapshot, files, local(payload["source_archive"]))
    summary["manifest_sha256"] = metadata["sha256"]
    return config, files, summary


@transfer()
def verify(snapshot):
    return inspect(snapshot)[2]


def restore_files(snapshot, config, files, tree, target):
    """Copy a verified campaign into staging, using the final published root for bindings."""
    files = dict(files)
    for name, item in files.items():
        copy(snapshot / name, tree / name)
        require(digest(tree / name) == item, CHANGED)
    # Rebind only the private, fully verified copy, never the snapshot.
    config = config.model_copy(update={"archive": None})
    archive = target / "recordings"
    (tree / CONFIG).write_text(config.model_dump_json(indent=2), encoding="utf-8")
    with closing(sqlite3.connect(tree / DB)) as db, db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("UPDATE service SET config=?,updated=0,message=NULL WHERE id=1", (config.fingerprint,))
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='hsr_arm'").fetchone():
            db.execute("DELETE FROM hsr_arm")
        db.execute(
            "UPDATE controls SET enabled=0,until=0,error=NULL,snapshot=NULL,action=NULL,request_id=NULL"
        )
        for spec in config.cameras:
            db.execute(
                "UPDATE controls SET source=? WHERE camera=?", (binding(spec, archive), spec.camera_id)
            )
        rows = db.execute("SELECT id,camera,epoch,seq FROM segments ORDER BY id")
        while batch := rows.fetchmany(256):
            db.executemany(
                "UPDATE segments SET path=? WHERE id=?",
                [(str(archive / cid / epoch / _name(seq)), row_id) for row_id, cid, epoch, seq in batch],
            )
    files[DB] = digest(tree / DB)
    files[CONFIG] = digest(tree / CONFIG)
    catalogs(tree, files, archive)


@transfer()
def restore(snapshot, destination):
    snapshot = directory(snapshot)
    config, files, summary = inspect(snapshot)
    with stage(destination, snapshot) as (tree, target):
        reserve(tree, summary["bytes"], max(2, config.reserve_gib))
        restore_files(snapshot, config, files, tree, target)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    make = commands.add_parser("create")
    make.add_argument("--home", type=Path, default=field_home(ROOT))
    make.add_argument("--destination", type=Path, required=True)
    for action in ("verify", "restore"):
        cmd = commands.add_parser(action)
        cmd.add_argument("--snapshot", type=Path, required=True)
        if action == "restore":
            cmd.add_argument("--destination", type=Path, required=True)
    args = vars(parser.parse_args(argv))
    action = args.pop("action")
    try:
        result = {"create": create, "verify": verify, "restore": restore}[action](**args)
        print(json.dumps(dict(action=action, verified=True, encrypted=False, **result), indent=2))
        return 0
    except (BackupError, WorkloadBusy) as exc:
        print(f"Field backup refused. {exc}", file=sys.stderr)
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, subprocess.SubprocessError):
        print(
            "Field backup refused. Check offline locks, local paths, archive identity and file integrity.",
            file=sys.stderr,
        )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
