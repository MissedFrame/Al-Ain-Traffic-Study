"""Publish completed loopback pilots as independent local Review Studio copies."""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
from uuid import UUID, uuid4

from dataset_tools.paths import _absolute_path_without_reparse
from desktop_validation import ROOT, isolated_config
from traffic_api.desktop import STATE
from traffic_api.desktop_review import _page
from traffic_api.field_export import shifts, NotReady
from traffic_api.field_store import load_config
from traffic_api import field_media_archive as archive

PILOTS = ROOT / "output/field-pilots"
LIBRARY = STATE / "test-runs"


def latest():
    def recent(filename):
        paths = list(PILOTS.glob("*/" + filename))
        for path in sorted(paths, key=lambda p: p.stat().st_mtime_ns, reverse=True):
            info = json.loads(path.read_bytes())
            if filename != "classification-comparison.json" or "dense_precision" in info:
                return info
        return {}

    dense, parallel = recent("classification-comparison.json"), recent("parallel-comparison.json")
    fleet, single = recent("precision-comparison.json"), recent("overhead-paired.json")
    featured = [
        (dense.get("production"), "90s + 180s / Production"),
        (parallel.get("parallel_precision"), "90s + 180s / Parallel inference"),
        (dense.get("dense_precision"), "90s + 180s / Dense precision"),
        (fleet.get("production_replay_id"), "10 cameras / Production replay"),
        (fleet.get("trial_id"), "10 cameras / Mixed trial replay"),
        (single.get("single"), "Camera 08 / Single-pass overhead"),
        (fleet.get("source"), "10 cameras / Production live test"),
        (fleet.get("live_id"), "10 cameras / Mixed live test"),
    ]
    return {k: (i, name) for i, (k, name) in enumerate(featured) if k}


def backup(source, target):
    archive._regular(source)
    with closing(sqlite3.connect(source.as_uri()+"?mode=ro", uri=True)) as old, closing(sqlite3.connect(target)) as new:
        old.backup(new)
        if new.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ValueError("Invalid source database")


def old_layout(config, saved):
    # Early line-only pilots predate site fields and configurable inference.
    # Accept only the complete original schema and its matching catalog digest.
    camera = {"camera_id", "name", "main", "sub", "line", "max_mbps"}
    root = {"relay_port", "segment_seconds", "reserve_gib", "shift_hours", "archive"}
    if config.model_fields_set - (root | {"cameras"}) or any(c.model_fields_set - camera for c in config.cameras):
        return False
    payload = config.model_dump_json(include={"cameras": {"__all__": camera}, **dict.fromkeys(root, True)})
    return hashlib.sha256(payload.encode()).hexdigest() == saved


def publish(home, featured):
    key = str(UUID(home.name))
    if key != home.name or home.parent != PILOTS or home.resolve() != home:
        raise ValueError("Invalid pilot path")
    destination = LIBRARY / key
    if destination.exists():
        if (destination / "run.json").is_file():
            return "already present"
        raise ValueError("Library entry exists without a manifest")
    archive._regular(home / "cameras.json")
    db_path = home / "field.sqlite3"
    archive._regular(db_path)
    with closing(sqlite3.connect(db_path.as_uri()+"?mode=ro", uri=True)) as db:
        count, done = db.execute("SELECT count(*),sum(state='done') FROM segments").fetchone()
        if not count or count != done:
            return "unfinished"
        saved, updated = db.execute("SELECT config,updated FROM service WHERE id=1").fetchone()
        if updated or db.execute("SELECT count(*) FROM controls WHERE enabled OR until>0").fetchone()[0]:
            return "active"
    config = load_config(home)
    if not isolated_config(config):
        raise ValueError("Requires a local simulation")
    legacy = not config.matches_catalog(saved, offline=True)
    if legacy and not old_layout(config, saved):
        raise ValueError("Configuration mismatch")
    stage = LIBRARY / (".pending-" + uuid4().hex)
    stage.mkdir()
    try:
        for name in ("cameras.json", "hsr.json"):
            if (home / name).is_file():
                archive._regular(home / name)
                shutil.copy2(home / name, stage / name)
        backup(db_path, stage / "field.sqlite3")
        camera_ids = {c.camera_id for c in config.cameras}
        for cid in camera_ids:
            folder = stage / "recordings" / cid
            folder.mkdir(parents=True)
            backup(archive._index(home / "recordings" / cid), folder / "archive.sqlite3")
        frames = byte_count = 0
        elapsed = 0.0
        with closing(sqlite3.connect(stage / "field.sqlite3")) as db, db:
            if db.execute("SELECT updated,config FROM service WHERE id=1").fetchone() != (0, saved):
                raise ValueError("The source is no longer closed")
            if legacy:
                db.execute("UPDATE service SET config=? WHERE id=1", (config.fingerprint,))
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='hsr_arm'").fetchone():
                db.execute("DELETE FROM hsr_arm")
            db.execute("UPDATE controls SET until=0,enabled=0")
            rows = db.execute("SELECT id,camera,epoch,seq,sha,result,state FROM segments").fetchall()
            if len(rows) != count or {r[1] for r in rows} != camera_ids:
                raise ValueError("Incomplete camera set")
            for row_id, cid, epoch, seq, sha, raw, state in rows:
                if state != "done":
                    raise ValueError("The source changed")
                original = Path(archive.sealed_preview(home / "recordings" / cid, epoch, seq, sha))
                relative = original.relative_to(home)
                target = stage / relative
                target.parent.mkdir(exist_ok=True)
                shutil.copy2(original, target)
                copy = Path(archive.sealed_preview(stage / "recordings" / cid, epoch, seq, sha))
                with copy.open("rb") as f:
                    if hashlib.file_digest(f, "sha256").hexdigest() != sha:
                        raise ValueError("Media digest mismatch")
                byte_count += copy.stat().st_size
                db.execute("UPDATE segments SET path=? WHERE id=?", (str(destination / relative), row_id))
                result = json.loads(raw)
                frames += result["frames"]
                elapsed += result.get("telemetry", {}).get("wall_ms", 0)
        tracks = events = unknown = unknown_events = shift_count = 0
        for cid in sorted(camera_ids):
            options = shifts(stage, cid)
            if not options or any(r["incomplete"] for r in options):
                raise ValueError("Unfinished shift")
            for opt in options:
                page = _page(stage, cid, opt["shift_id"], "all", 0)
                tracks += page["total"]
                events += page["scope"]["events"]
                unknown += page["unknown"]
                unknown_events += page["unknown_crossings"]
                shift_count += 1
        profiles = sorted({c.scene_profile.replace("_", " ") for c in config.cameras if c.scene_profile})
        stamp = datetime.fromtimestamp(db_path.stat().st_mtime, timezone.utc).isoformat()
        label = " + ".join(profiles) or ("Legacy" if legacy else "Standard")
        order, name = featured.get(key, (100, f"{len(camera_ids)} cam / {label}"))
        manifest = dict(id=key, name=name, order=order, saved=stamp, cameras=len(camera_ids),
                        shifts=shift_count, segments=count, frames=frames, tracks=tracks, crossings=events,
                        unknown=unknown, unknown_crossings=unknown_events, bytes=byte_count, legacy=legacy,
                        hsr=(stage / "hsr.json").is_file(), fps=round(frames*1000/elapsed, 2) if elapsed else None)
        (stage / "run.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        stage.rename(destination)
        return f"published {name} / {tracks} tracks / {events} crossings"
    finally:
        if stage.exists() and stage.parent == LIBRARY and stage.resolve() == stage and stage.name.startswith(".pending-"):
            shutil.rmtree(stage)


def main():
    LIBRARY.mkdir(parents=True, exist_ok=True)
    _absolute_path_without_reparse(LIBRARY)
    _absolute_path_without_reparse(PILOTS)
    featured = latest()
    failed = 0
    for f in sorted(PILOTS.glob("*/field.sqlite3"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            message = publish(f.parent, featured)
        except (OSError, sqlite3.Error, ValueError, KeyError, NotReady) as exc:
            failed += 1
            message = f"skipped {type(exc).__name__} {exc}"
        print(f.parent.name, message, flush=True)
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(main())
