"""Read-only, wall-clock survey health log. Does not start or arm a camera."""

from datetime import datetime, timezone
import argparse
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend/src"))

from traffic_api.field_store import field_home, FieldStore, HEARTBEAT_LIMIT
from traffic_api.hsr_schedule import deadlines, armed
from traffic_api.hsr_project import load_plan
from traffic_api.hsr_survey import collect


def sample(home, config, windows, now):
    due = {cid for cid, start, end in windows if start <= now < end}
    with FieldStore(home).db() as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        state = db.execute("SELECT updated,config FROM service WHERE id=1").fetchone()
        live = bool(
            state and state["config"] == config.fingerprint and -1 <= now - state["updated"] < HEARTBEAT_LIMIT
        )
        active = bool(armed(db))
        cameras = {}
        for row in db.execute("SELECT camera,snapshot FROM controls"):
            data = json.loads(row["snapshot"] or "{}")
            analysis = data.get("analysis", {})
            cameras[row["camera"]] = dict(
                state=data.get("state"),
                segments=data.get("segments"),
                gaps=data.get("gaps"),
                pending=analysis.get("pending"),
                failed=analysis.get("failed"),
                lag=analysis.get("lag_seconds"),
                frames=analysis.get("frames"),
            )
    return dict(
        utc=datetime.fromtimestamp(now, timezone.utc).isoformat(),
        service_online=live,
        scheduler_enabled=active,
        due=sorted(due),
        cameras=cameras,
        offline_during_capture=sorted(
            cid for cid in due if not live or cameras.get(cid, {}).get("state") != "recording"
        ),
        free_bytes=shutil.disk_usage(config.archive_root(home)).free,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, default=field_home(ROOT))
    parser.add_argument("--seconds", type=int, default=604800)
    parser.add_argument("--interval", type=int, default=60)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not 1 <= args.seconds <= 604800 or not 1 <= args.interval <= 300:
        parser.error("Use 1 to 604800 seconds and an interval of 1 to 300 seconds.")
    home = args.home.absolute()
    plan, config = load_plan(home)
    if not config or not (home / "field.sqlite3").is_file():
        parser.error("Initialize Field Cameras before collecting evidence.")
    output = args.output or ROOT / "output/hsr-watch" / str(uuid4())
    output.mkdir(parents=True, exist_ok=False)
    print("Read-only health log", output, flush=True)
    began = time.monotonic()
    last = began
    samples = alerts = 0
    with (output / "health.ndjson").open("x", encoding="utf-8") as stream:
        while True:
            now = time.monotonic()
            try:
                current, cameras = load_plan(home)
                if not cameras:
                    raise ValueError("Camera configuration unavailable")
                info = sample(home, cameras, list(deadlines(current, cameras)), time.time())
                info["configuration_changed"] = (plan, config) != (current, cameras)
                plan, config = current, cameras
                info["sampling_gap"] = now - last > args.interval + 5
                warning = bool(
                    info["configuration_changed"]
                    or info["sampling_gap"]
                    or not info["service_online"]
                    or info["offline_during_capture"]
                    or any(c["failed"] for c in info["cameras"].values())
                    or info["free_bytes"] < config.reserve_gib * 1024**3
                )
            except (OSError, sqlite3.Error, ValueError, OverflowError, KeyError):
                info = {"utc": datetime.now(timezone.utc).isoformat(), "unavailable": True}
                warning = True
            samples += 1
            alerts += int(warning)
            print(json.dumps(dict(**info, alert=warning)), file=stream, flush=True)
            last = now
            remaining = args.seconds - (now - began)
            if remaining <= 0:
                break
            time.sleep(min(args.interval, remaining))
    status = collect(home, *load_plan(home))[0]
    summary = dict(
        elapsed_seconds=time.monotonic() - began,
        samples=samples,
        alerts=alerts,
        coverage=status,
        all_site_quarters_covered=all(s["complete"] == s["expected"] for s in status["sites"]),
    )
    (output / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(
        f"Completed {samples} samples with {alerts} alerts. Reconcile gaps, clock drift and physical counter logs separately."
    )
    return int(bool(alerts) or not summary["all_site_quarters_covered"])


if __name__ == "__main__":
    raise SystemExit(main())
