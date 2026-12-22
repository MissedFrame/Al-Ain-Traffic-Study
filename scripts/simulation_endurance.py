"""Eight isolated RTSP cameras and the Windows recorder. Never starts a field project."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import ctypes
from datetime import datetime, timezone
from hashlib import file_digest
import json
import os
from pathlib import Path
import runpy
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import traceback
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
INPUTS = ROOT / "output/simulation-8"
PILOTS = ROOT / "output/field-pilots"
REPORTS = ROOT / "output/simulated-endurance"
DAY = 86400
CAMERAS = tuple(f"cam{n:02}" for n in range(1, 9))


def stamp():
    return datetime.now(timezone.utc).isoformat()


def write(path, obj):
    # Readers must never see a truncated status record on shutdown.
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, indent=2, allow_nan=False), encoding="utf8")
    for retry in range(10):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if retry == 9:
                raise
            time.sleep(.05)


def read(path):
    return json.loads(path.read_bytes())


def require_local(path):
    path = Path(path)
    if path.drive.upper() != "D:" or not path.is_absolute() or path.resolve() != path:
        raise ValueError("Expected an absolute local D-drive path without redirection")
    return path


@contextmanager
def awake():
    # Only block automatic idle sleep while this thread is active. Never change power plans.
    set_state = ctypes.windll.kernel32.SetThreadExecutionState
    if not set_state(0x80000001):
        raise OSError("Cannot request continuous operation")
    try:
        yield
    finally:
        set_state(0x80000000)


def prepare(home, settings, fixtures, seconds):
    manifest = read(fixtures / "selected.json")
    if (len(manifest) != len(CAMERAS) or len({r["main"]["sha256"] for r in manifest}) != len(CAMERAS)):
        raise ValueError("Eight distinct main sources are required")
    for n, (cid, src, spec) in enumerate(zip(CAMERAS, manifest, settings["cameras"], strict=True), 1):
        fmt = src["main"]["format"]
        if (cid != src["id"] or cid != spec["camera_id"] or
                (fmt["width"], fmt["height"], fmt["codec_name"], fmt["r_frame_rate"]) !=
                (1920, 1080, "h264", "25/1") or not 0 < fmt["peak_1s_mbps"] <= 4):
            raise ValueError("Invalid source identity, cadence, size or bitrate")
        for key in ("main", "sub"):
            item = src[key]
            path = fixtures / item["file"]
            if path.parent != fixtures or path.resolve() != path or not path.is_file():
                raise ValueError("Unexpected input location")
            target = home / f"source-{n:02}-{key}.mp4"
            with path.open("rb") as original, target.open("xb") as copy:
                shutil.copyfileobj(original, copy)
            with target.open("rb") as media:
                if file_digest(media, "sha256").hexdigest() != item["sha256"]:
                    raise ValueError(f"Changed fixture {cid} {key}")
        spec.update(max_mbps=4)
    # Allow first-segment sealing, start checks, boundary probes and controlled shutdown.
    settings.update(defer_analysis_during_capture=True, segment_seconds=60, shift_hours=(seconds + 900) / 3600, reserve_gib=10)
    write(home / "cameras.json", settings)
    write(home / "sources.json", manifest)


def check_startup(data):
    # The regular watch counts changes relative to its first sample. A
    # freshly created simulation cannot accept losses before that sample.
    for row in data["cameras"]:
        if any(row.get(key, 0) for key in ("gaps", "restarts", "callback_errors")):
            raise RuntimeError(f"Startup discontinuity on {row['camera_id']}")


def wait_ready(home, cfg, sources):
    from traffic_api import desktop_endurance as monitor
    limit = time.monotonic() + 220
    while time.monotonic() < limit:
        if any(p.process.poll() is not None for p in sources.children.values()):
            raise RuntimeError("A simulated source exited during startup")
        try:
            data = monitor.status(home)
            check_startup(data)
            trial = monitor.Endurance(cfg)
            trial.observe(data)
            if (not trial.issues and all(not r.issues and not r.preview_misses for r in trial.cameras.values())
                    and all(row["segments"] > 0 and row["state"] == "recording" and
                            not row["analysis"]["enabled"] for row in data["cameras"])):
                for spec in cfg.cameras:
                    monitor._head(cfg.archive_root(home) / spec.camera_id, spec, trial.cameras[spec.camera_id])
                return
        except monitor.ERRORS:
            pass
        time.sleep(1)
    raise TimeoutError("The eight cameras did not reach a healthy sealed state")


def observe(folder, home, sources, seconds, update):
    from desktop_validation import running
    from traffic_api import desktop_endurance as monitor, desktop_qualification as qual
    cfg = monitor.load_config(home)
    plan = monitor.preflight(home, seconds)
    write(folder / "preflight.json", plan)
    needed = monitor._capacity(cfg, cfg.shift_hours * 3600)
    if (plan["source"] != "simulation" or cfg.archive or not plan["preflight_passed"]
            or plan["archive_free_bytes"] < needed):
        raise ValueError("Preflight failed. See preflight.json")
    update("starting", required_bytes=needed, free_bytes=plan["archive_free_bytes"])
    try:
        sources.start()
        with running(home) as (client, _):
            update("probing")
            probe = qual.probe(home, sample=3, parallel=4, seconds=seconds)
            write(folder / "probe.json", probe)
            if not probe["streams_passed"]:
                raise RuntimeError("Stream probe failed")
            def control(action, cid="all"):
                client.post("/api/field/control", json={"camera_id": cid, "action": action}).raise_for_status()
            update("sealing")
            try:
                # Spread periodic H.264 decode and disk flushes across the
                # minute. The timed interval still observes all eight feeds.
                for index, cid in enumerate(CAMERAS):
                    if index:
                        time.sleep(6.5)
                    control("record", cid)
                wait_ready(home, cfg, sources)
                with (folder / "progress.jsonl").open("x", encoding="utf8") as journal:
                    def progress(record):
                        print(json.dumps(record, separators=(",", ":")), file=journal, flush=True)
                        rows = record["cameras"].values()
                        update("recording", start_utc=record["start_utc"], elapsed=record["duration_seconds"],
                               samples=record["samples"], alerts=record["issues"],
                               camera_alerts={k:v["issues"] for k,v in record["cameras"].items() if v["issues"]},
                               segments=sum(x["segments_added"] for x in rows),
                               gaps=sum(x["gaps_added"] for x in rows),
                               restarts=sum(x["restarts"] for x in rows),
                               preview_misses={k:v["preview_misses"] for k,v in record["cameras"].items()},
                               free_bytes=shutil.disk_usage(home).free)
                    watched = monitor.watch(home, seconds=seconds, interval=5, max_delay=60,
                                            physical_confirmed=False, progress=progress)
                    write(folder / "watch.json", watched)
            finally:
                control("stop")
                deadline = time.monotonic() + 110
                while time.monotonic() < deadline:
                    rows = client.get("/api/field").raise_for_status().json()["cameras"]
                    if len(rows) == 8 and all(not r["desired_running"] and r["state"] == "stopped" for r in rows):
                        write(folder / "stopped.json", rows)
                        break
                    time.sleep(.5)
                else:
                    raise TimeoutError("Recorder did not report a controlled stop")
    finally:
        sources.close()
    result = qual.assess(home, folder / "probe.json", folder / "watch.json")
    write(folder / "assessment.json", result)
    return watched, result


def verdict(watch, assessment, integrity, seconds):
    complete = (watch["duration_met"] and not watch["interrupted"]
                and watch["requested_seconds"] == seconds and watch["duration_seconds"] >= seconds)
    for item in (watch, assessment):
        if (item["source"] != "simulation" or item["physical_confirmed"] is not False
                or set(item["cameras"]) != set(CAMERAS)):
            raise ValueError("Wrong source or number of cameras")
    if set(integrity["cameras"]) != set(CAMERAS):
        raise ValueError("Missing camera verification")
    recorded = bool(complete and watch["capture_passed"] and integrity["passed"])
    passed = recorded and assessment["capture_passed"]
    return dict(duration_met=complete, main_recording_passed=recorded,
                archive_verified=integrity["passed"], simulation_passed=passed,
                simulated_24h_passed=seconds == DAY and passed, physical_qualification=False,
                live_analysis_tested=False)


def run(seconds):
    from traffic_api.python_runtime import python_command
    for path in (ROOT, INPUTS, PILOTS, REPORTS, Path(tempfile.gettempdir()), Path(sys.executable)):
        require_local(path)
    if not 120 <= seconds <= DAY:
        raise ValueError("Use 120 through 86400 seconds")
    run_id = str(uuid4())
    folder, home = REPORTS / run_id, PILOTS / run_id
    folder.mkdir(parents=True)
    home.mkdir(parents=True)
    state = dict(run_id=run_id, pid=os.getpid(), source="simulation", requested_seconds=seconds,
                 home=str(home), reports=str(folder), created=stamp(), physical_qualification=False)
    def update(stage, **fields):
        state.update(stage=stage, updated=stamp(), **fields)
        write(folder / "status.json", state)
        print(state["updated"], stage, run_id, state.get("elapsed", 0), state.get("samples", 0), flush=True)
    update("preparing")
    try:
        with awake():
            script = runpy.run_path(str(ROOT / "scripts/field-pilot.py"))
            factory = script["Sources"]
            for port in (38671, 38672):
                with socket.socket() as sock:
                    sock.bind(("127.0.0.1", port))
            factory.__init__.__globals__.update(BIND=38671, RELAY=38672)
            sources = factory(home, 8, 1920, (seconds + 900) / 3600, normalized=True)
            prepare(home, read(home / "cameras.json"), INPUTS, seconds)
            watch, result = observe(folder, home, sources, seconds, update)
            update("verifying", elapsed=watch["duration_seconds"], samples=watch["samples"],
                   capture_passed=watch["capture_passed"], combined_capture_passed=result["capture_passed"])
            # Check the entire archive, including startup and shutdown. Run even after monitor failures.
            command = python_command(ROOT / "vision-openvino/.venv/Scripts/python.exe",
                                     [str(ROOT / "scripts/verify_simulated_archive.py"), run_id])
            subprocess.run(command, cwd=ROOT, check=True, creationflags=subprocess.CREATE_NO_WINDOW)
            integrity = read(folder / "media.json")
            decision = verdict(watch, result, integrity, seconds)
            update("finished", **decision)
            return 0 if decision["simulation_passed"] else 1
    except BaseException as exc:
        (folder / "failure.log").write_text(traceback.format_exc(), encoding="utf8")
        update("aborted", error=str(exc)[:400], simulated_24h_passed=False)
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=DAY, help="Real-time observation, excluding startup")
    args = parser.parse_args()
    sys.exit(run(args.seconds))
