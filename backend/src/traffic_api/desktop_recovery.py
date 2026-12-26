"""Offline, local Windows workstation recovery. No in-place writes to live campaign data."""
from __future__ import annotations

from contextlib import ExitStack, closing
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import re
import sqlite3
from uuid import UUID

from scripts.study_backup import BackupError, plain, require, safe_name
from .desktop_access import PERMISSIONS, SID, windows_identity
from .desktop_projects import _valid_id
from .field_media_archive import iter_segments
from .field_store import camera_identity

# The original field backup command is also used independently by field deployments.
_spec = importlib.util.spec_from_file_location(
    "field_backup", Path(__file__).resolve().parents[3] / "scripts/field-backup.py"
)
field = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(field)

FORMAT = "al-ain-workstation-v1"
MANIFEST = "workstation.json"
REGISTRY = "desktop/access/accounts.sqlite3"
INVALID = "Invalid workstation snapshot, project data or account registry."
CHANGED = "Source changed during backup. Close desktop and recorder processes and retry."
EMPTY = "No desktop accounts, managed campaigns or configured field home found."
PROJECT = "desktop/projects/"
IMPORT = "desktop/imports/"


def _local(path):
    path = field.local(path)
    if os.name == "nt":
        import ctypes
        # A mapped network drive can have a conventional drive letter.
        require(ctypes.windll.kernel32.GetDriveTypeW(str(path.anchor)) in (2, 3),
                "Use a fixed or removable local drive.")
    return path


def _kind(name):
    safe_name(name)
    if name == "field":
        return "field"
    if name.startswith(PROJECT) and _valid_id(name[len(PROJECT):]):
        return "project"
    if name.startswith(IMPORT):
        key = UUID(name[len(IMPORT):])
        if key.version == 4 and IMPORT + str(key) == name:
            return "import"
    raise BackupError(INVALID)


def _inventory(data_dir, home, desktop):
    campaigns = {}
    registry = None
    if os.path.lexists(desktop):
        field.directory(desktop)
        if os.path.lexists(desktop / "access"):
            field.directory(desktop / "access")
            registry = desktop / "access/accounts.sqlite3"
            field.sqlite_stamp(registry)
        for prefix in (PROJECT, IMPORT):
            library = desktop / prefix.split("/")[1]
            if not os.path.lexists(library):
                continue
            for path in field.directory(library).iterdir():
                if path.name.startswith("."):
                    continue  # unpublished staging directories
                field.directory(path)
                name = prefix + path.name
                _kind(name)
                campaigns[name] = path
    require(registry or not campaigns, "Restore the missing workstation account registry first.")
    if home is not None or os.path.lexists(data_dir / "field"):
        path = field.directory(_local(home) if home is not None else data_dir / "field")
        if path not in campaigns.values() and (home is not None or any(path.iterdir())):
            campaigns["field"] = path
    require(registry or campaigns, EMPTY)
    require(len({name.casefold() for name in campaigns}) == len(campaigns), INVALID)
    return registry, campaigns


def _account_counts(db, *, authorize=False):
    db.execute("PRAGMA trusted_schema=OFF")
    users = dict(db.execute("SELECT sid, role FROM users"))
    require("admin" in users.values() and all(
        re.fullmatch(SID, sid) and role in PERMISSIONS and role != "unassigned"
        for sid, role in users.items()
    ), INVALID)
    if authorize:
        require(users.get(windows_identity()[0]) == "admin",
                "Run desktop backup as an assigned Windows workstation administrator.")
    triggers = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    require({"immutable_DELETE", "immutable_UPDATE"} <= triggers, INVALID)
    return len(users), db.execute("SELECT count(*) FROM events").fetchone()[0]


def _watch(stack, path):
    # Observe commits even when an existing WAL absorbs writes to a sidecar.
    stamp = field.sqlite_stamp(path)
    db = stack.enter_context(closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)))
    version = db.execute("PRAGMA data_version").fetchone()

    def check():
        require(field.sqlite_stamp(path) == stamp and db.execute("PRAGMA data_version").fetchone() == version, CHANGED)

    return db, check


def _draft_files(home, kind):
    """Projects can have tube surveys and imports can have sealed video before first startup."""
    require(not any(os.path.lexists(home / name) for name in (field.REVIEW, field.TMC)), INVALID)
    files = {key: home / key for key in (field.CONFIG, field.PLAN) if os.path.lexists(home / key)}
    files.update(field.survey_databases(home))
    archive = home / "recordings"
    if kind == "import":
        directory = field.directory(archive / "cam01")
        index = directory / "archive.sqlite3"
        files[index.relative_to(home).as_posix()] = index
        segment, = iter_segments(directory)
        source = Path(segment["path"])
        files[source.relative_to(home).as_posix()] = source
    elif os.path.lexists(archive):
        require(not any(field.directory(archive).iterdir()), "Reconcile uncatalogued recordings first.")
    return files


def _capture(home, target, kind, stack, watches):
    if kind == "import":
        from .desktop_import import _read
        _read(home)
    target.mkdir(parents=True)
    metadata = {"capture": None, "extras": {}}
    extra = metadata["extras"]
    files = {}
    if os.path.lexists(home / field.DB):
        cfg = field.load_config(home)
        _local(cfg.archive_root(home))
        if kind != "field":
            require(not cfg.archive and not cfg.workers and cfg.local_worker, INVALID)
        # The nested field snapshot protects its own copy. Keep watching any
        # later decisions or scheduler starts while other campaigns copy.
        databases = [home / field.DB, *field.survey_databases(home).values()]
        if os.path.lexists(home / field.REVIEW):
            databases.append(home / field.REVIEW)
        if os.path.lexists(home / field.TMC):
            databases.append(home / field.TMC)
        for db in databases:
            _, check = _watch(stack, db)
            watches.append(check)
        result = field.create(home, target / "capture")
        metadata["capture"] = result["manifest_sha256"]
    else:
        files.update(_draft_files(home, kind))
    for key in ("tube-header.csv", "import.json", "source.mp4"):
        if os.path.lexists(home / key):
            files[key] = home / key
    for name, source in files.items():
        dest = target / safe_name(name)
        field.reserve(target, field.stamp(source)[2])
        if name.endswith(".sqlite3"):
            _, check = _watch(stack, source)
            watches.append(check)
            field.database(source, dest)
        else:
            field.copy(source, dest)
        extra[name] = field.digest(dest)
        if not name.endswith(".sqlite3"):
            require(field.digest(source) == extra[name], CHANGED)
    return metadata


def _validate_extras(tree, kind, metadata, config, files):
    """Accept only files with a defined role. Never trust arbitrary manifest paths."""
    extras = metadata["extras"]
    allowed = {"tube-header.csv"}
    if not metadata["capture"]:
        require(field.CONFIG in extras or field.PLAN in extras, INVALID)
        allowed.update({field.CONFIG, field.PLAN})
        if field.CONFIG in extras:
            config = field.FieldConfig.model_validate_json((tree / field.CONFIG).read_bytes())
            require(not config.archive, INVALID)
        for name, path in field.survey_databases(tree).items():
            allowed.add(name)
            field.check_tubes(path)
    if kind == "project" or field.PLAN in extras:
        plan = (tree / "capture" if metadata["capture"] else tree) / field.PLAN
        require(plan.stat().st_size <= field.MAX_PLAN_BYTES, INVALID)
        project = field.Project.model_validate_json(plan.read_bytes())
        if kind == "project":
            require(config and project.project_id == tree.name, INVALID)
    if kind != "field":
        require(config and not config.archive and not config.workers and config.local_worker, INVALID)
    if kind == "import":
        allowed.update({"import.json", "source.mp4"})
        info = tree / "import.json"
        require(info.stat().st_size <= 131072 and len(config.cameras) == 1, INVALID)
        item = json.loads(info.read_bytes())
        require(item["id"] == tree.name, INVALID)
        if not metadata["capture"]:
            directory = tree / "recordings/cam01"
            index = directory / "archive.sqlite3"
            with field.immutable(index) as db:
                require(not db.execute("SELECT 1 FROM epochs WHERE closed IS NULL").fetchone(), INVALID)
                identity = db.execute("SELECT camera_identity FROM archive_identity WHERE id=1").fetchone()
                require(identity and identity[0] == camera_identity(config.cameras[0]), INVALID)
            segment, = iter_segments(directory)
            allowed.add(index.relative_to(tree).as_posix())
            allowed.add(Path(segment["path"]).relative_to(tree).as_posix())
            require(segment["sha256"] == item["media_sha256"], INVALID)
        media, = (entry for name, entry in files.items() if name.endswith(".mp4"))
        require(item["media_sha256"] == media["sha256"] and
                item["sha256"] == extras.get("source.mp4", media)["sha256"], INVALID)
    require(set(extras) <= allowed, INVALID)


def _inspect(snapshot, expected_sha256=None):
    tree = field.directory(_local(snapshot))
    manifest = tree / MANIFEST
    receipt = field.digest(manifest)
    if expected_sha256 is not None:
        require(receipt["sha256"] == expected_sha256, "The snapshot does not match the saved receipt.")
    require(receipt["size"] <= 64 * 1024**2, INVALID)
    payload = json.loads(manifest.read_bytes())
    campaigns = payload["campaigns"]
    registry = payload["registry"]
    require(payload["format"] == FORMAT and isinstance(campaigns, dict), INVALID)
    require(len({key.casefold() for key in campaigns}) == len(campaigns), INVALID)
    require(registry or set(campaigns) == {"field"}, INVALID)
    # Check the complete tree for links before following any manifest entry.
    actual = {safe_name(p.relative_to(tree).as_posix()) for p in field.regular_tree(tree)}
    expected = {MANIFEST}
    accounts = events = segments = size = 0
    if registry:
        expected.add(REGISTRY)
        require(field.digest(tree / REGISTRY) == registry, INVALID)
        with field.immutable(tree / REGISTRY) as db:
            accounts, events = _account_counts(db)
        size += registry["size"]
    captures = {}
    for name, metadata in campaigns.items():
        kind = _kind(name)
        home = tree / name
        extra = metadata["extras"]
        require(isinstance(extra, dict), INVALID)
        for key, item in extra.items():
            expected.add(name + "/" + safe_name(key))
            require(field.digest(home / key) == item, INVALID)
            size += item["size"]
        config, files = None, extra
        if metadata["capture"]:
            config, files, summary = field.inspect(home / "capture")
            require(summary["manifest_sha256"] == metadata["capture"], INVALID)
            captures[name] = (config, files)
            expected.update(name + "/capture/" + f for f in (*files, field.MANIFEST))
            segments += summary["sealed_segments"]
            size += summary["bytes"]
        elif kind == "import":
            segments += 1
        _validate_extras(home, kind, metadata, config, files)
    require(expected == actual and receipt == field.digest(manifest), INVALID)
    return payload, captures, dict(manifest_sha256=receipt["sha256"], campaigns=len(campaigns),
                                   segments=segments, accounts=accounts, audit_events=events, bytes=size)


@field.transfer()
def create(data_dir, destination, home=None, *, state_dir=None):
    """Accept the same isolated state_dir override as desktop.session for rehearsal."""
    data_dir = field.directory(_local(data_dir))
    destination = _local(destination)
    desktop = _local(state_dir) if state_dir is not None else data_dir / "desktop"
    registry, sources = _inventory(data_dir, home, desktop)
    payload = dict(format=FORMAT, created_utc=datetime.now(timezone.utc).isoformat(), registry=None, campaigns={})
    with field.stage(destination, data_dir, desktop, *sources.values()) as (tree, _), ExitStack() as stack:
        watches = []
        if registry:
            db, check = _watch(stack, registry)
            watches.append(check)
            _account_counts(db, authorize=True)
            field.reserve(tree, field.stamp(registry)[2])
            field.database(registry, tree / REGISTRY)
            payload["registry"] = field.digest(tree / REGISTRY)
        for name, source in sources.items():
            payload["campaigns"][name] = _capture(source, tree / name, _kind(name), stack, watches)
        with (tree / MANIFEST).open("x", encoding="utf-8") as out:
            json.dump(payload, out, separators=(",", ":"), sort_keys=True)
            out.flush()
            os.fsync(out.fileno())
        result = verify(tree)
        require(_inventory(data_dir, home, desktop) == (registry, sources), CHANGED)
        for name, source in sources.items():
            require(os.path.lexists(source / field.DB) == bool(payload["campaigns"][name]["capture"]), CHANGED)
        for check in watches:
            check()
    return result


@field.transfer()
def verify(snapshot, expected_sha256=None):
    return _inspect(snapshot, expected_sha256)[2]


@field.transfer()
def restore(snapshot, destination, expected_sha256=None):
    snapshot = field.directory(_local(snapshot))
    payload, captures, result = _inspect(snapshot, expected_sha256)
    with field.stage(_local(destination), snapshot) as (tree, target):
        field.reserve(tree, result["bytes"], max([2, *(cfg.reserve_gib for cfg, _ in captures.values())]))

        def recover(name, receipt):
            field.copy(snapshot / name, tree / name)
            require(field.digest(tree / name) == receipt, INVALID)

        if payload["registry"]:
            recover(REGISTRY, payload["registry"])
        for name, metadata in payload["campaigns"].items():
            path = tree / name
            path.mkdir(parents=True)
            if name in captures:
                config, files = captures[name]
                field.restore_files(snapshot / name / "capture", config, files, path, target / name)
            for key, receipt in metadata["extras"].items():
                recover(name + "/" + key, receipt)
            if _kind(name) == "import":
                from .desktop_import import _read
                _read(path, verify=True)
    return result
