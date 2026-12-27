"""Windows-only acceptance checks. Operate exclusively on disposable loopback pilots."""
from contextlib import contextmanager
from hashlib import file_digest
import json
from pathlib import Path
import runpy
import shutil
import socket
import subprocess
import sys
import time
from uuid import uuid4
from zipfile import ZipFile

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend/src"))
from traffic_api.desktop import recorder_args, session
from traffic_api.field_store import load_config


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def attach_sources(home, settings):
    folder = ROOT / "output/hsr-youtube-ten"
    manifest = json.loads((folder / "sources.json").read_bytes())
    if len(manifest) != 10 or len({item["main"]["sha256"] for item in manifest}) != 10:
        raise ValueError("Expected ten unique normalized H.264 traffic videos")
    for i, (source, spec) in enumerate(zip(manifest, settings["cameras"], strict=True), 1):
        if source["camera"] != spec["camera_id"]:
            raise ValueError("Mixed input camera order")
        spec["name"] = f"{i:02} " + source["label"].replace("one-way ", "")
        for key in ("main", "sub"):
            path = folder / f"source-{i:02}-{key}.mp4"
            if digest(path) != source[key]["sha256"]:
                raise ValueError(f"Archived fixture changed for {i} {key}")
            shutil.copyfile(path, home / path.name)
    shutil.copyfile(folder / "sources.json", home / "sources.json")


def isolated_config(cfg):
    workers = [w.model_dump() for w in cfg.workers]
    allowed = [] if cfg.local_worker else [{"worker_id": "testnode", "ssh_alias": "loopback"}]
    return (not cfg.archive and workers == allowed
            and all(not url or url.startswith("rtsp://127.0.0.1:")
                    for spec in cfg.cameras for url in (spec.main, spec.sub)))


@contextmanager
def running(home, *, loopback_worker=False):
    cfg = load_config(home)
    if (home.parent != ROOT / "output/field-pilots" or home.resolve() != home or not isolated_config(cfg)
            or cfg.local_worker == loopback_worker or (home / "field.sqlite3").exists()):
        raise ValueError("Expected a fresh local simulation")
    with session(home) as desk, httpx.Client(
        base_url=f"http://127.0.0.1:{desk.port}", headers=desk.headers(), trust_env=False, timeout=180
    ) as client, (home / "recorder.log").open("xb") as log:
        client.get("/?workspace=wall").raise_for_status()
        assert client.get("/api/field", headers={"X-AlAin-Desktop": "invalid"}).status_code == 404
        assert client.get("/guest").status_code == 404
        recorder = subprocess.Popen(
            recorder_args("run", home), cwd=ROOT, stdin=subprocess.DEVNULL,
            stdout=log, stderr=log, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        try:
            deadline = time.monotonic() + 60
            while not client.get("/api/field").raise_for_status().json()["online"]:
                if recorder.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError("Recorder failed to become ready. See recorder.log")
                time.sleep(.5)
            yield client, desk
        finally:
            if recorder.poll() is None:
                stop = subprocess.run(recorder_args("stop", home), timeout=100)
                if stop.returncode and recorder.poll() is None:
                    (home / "field.stop").touch()
            if recorder.wait(timeout=90):
                raise RuntimeError("Recorder exited with an error")
            assert not client.get("/api/field").json()["online"]


def smoke(desk, home, n, *, focus):
    result = home / "windows-smoke.json"
    args = ["--smoke", result, "--expect-cameras", n, "--expect-previews", n if focus else 0,
            "--timeout", 60]
    args.append("--exercise-windows")
    if focus:
        args.append("--exercise-focus")
    if desk.launch(*args, timeout=85) or not result.is_file():
        raise RuntimeError(f"Windows smoke test failed, inspect {result}")
    print("Windows operator smoke passed", flush=True)


def verify_pictures(home):
    """Match H.264 picture payloads in order, allowing the loopback source to wrap."""
    from traffic_api.field_media_archive import iter_segments

    def pictures(path):
        result = subprocess.run([
            str(ROOT / ".toolchain/ffmpeg/bin/ffmpeg.exe"), "-loglevel", "error", "-nostdin",
            "-i", str(path), "-map", "0:v:0", "-c:v", "copy", "-bsf:v",
            "h264_mp4toannexb,filter_units=pass_types=1-5", "-f", "framehash", "-hash", "sha256", "-"
        ], capture_output=True, timeout=90, creationflags=subprocess.CREATE_NO_WINDOW, check=True)
        return [row.split(b",")[-1].strip() for row in result.stdout.splitlines()
                if row and not row.startswith(b"#")]

    counts = {}
    for camera in load_config(home).cameras:
        cid = camera.camera_id
        original = pictures(home / f"source-{cid[3:]}-main.mp4")
        actual = []
        for segment in iter_segments(home / "recordings" / cid):
            actual.extend(pictures(segment["path"]))
        offsets = [j for j, picture in enumerate(original) if actual and picture == actual[0]]
        if not any(all(original[(j+k) % len(original)] == p for k, p in enumerate(actual)) for j in offsets):
            raise ValueError("Missing, reordered or altered H.264 picture sequence on " + cid)
        counts[cid] = len(actual)
    (home / "picture-parity.json").write_text(json.dumps(counts, indent=2))
    print("Verified H.264 pictures", sum(counts.values()), flush=True)


def demo(*, automated=False):
    """A short, local recording of simulated sources with a bounded disk budget."""
    home = ROOT / "output/field-pilots" / str(uuid4())
    if home.resolve() != home or shutil.disk_usage(ROOT).free < 8 * 1024**3:
        raise RuntimeError("Use an unlinked output volume with 8 GiB free for the demo.")
    home.mkdir(parents=True)
    print("Demo folder:", home, flush=True)
    factory = runpy.run_path(str(ROOT / "scripts/field-pilot.py"))["Sources"]
    for port in (19555, 20555):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", port))
    sources = factory(home, 10, 1920, 5 / 60, normalized=True)
    path = home / "cameras.json"
    settings = json.loads(path.read_bytes())
    attach_sources(home, settings)
    for camera in settings["cameras"]:
        camera["name"] = camera["name"][:3] + "DEMO · " + camera["name"][3:]
    settings["segment_seconds"] = 5
    path.write_text(json.dumps(settings))
    try:
        sources.start()
        with running(home) as (client, desk):
            client.post("/api/field/control", json={"camera_id": "all", "action": "record"}).raise_for_status()
            if automated:
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline:
                    rows = client.get("/api/field").raise_for_status().json()["cameras"]
                    if len(rows) == 10 and all(row["latest_clip"] and row["preview"] for row in rows):
                        break
                    time.sleep(.5)
                else:
                    raise TimeoutError("Waiting for simulated media")
                smoke(desk, home, 10, focus=True)
            elif desk.launch():
                raise RuntimeError("The demo workspace did not start.")
            client.post("/api/field/control", json={"camera_id": "all", "action": "stop"}).raise_for_status()
    finally:
        sources.close()
    return 0


def run_live(home, check, sources, args):
    from traffic_api.python_runtime import python_command

    folder = ROOT / "output/desktop-endurance" / home.name

    def measure(script, action, *options):
        folder.mkdir(parents=True, exist_ok=True)
        cmd = python_command(ROOT / "backend/.venv/Scripts/python.exe", [
            str(ROOT / "scripts" / script), action, "--home", str(home),
            "--report", str(folder / (action + ".json")), *options,
        ])
        subprocess.run(cmd, cwd=ROOT, timeout=180, check=True)

    with running(home, loopback_worker=args.loopback_worker) as (client, desk):
        if args.qualify:
            # Both evidence records must cover the same duration. Give the recorder
            # two full rotations for finalization and publication of a sealed segment.
            watch_seconds = max(7, 2 * args.segment_seconds + 2)
            measure("desktop-qualify.py", "probe", "--sample", "2", "--parallel", "4", "--seconds", str(watch_seconds))

        def operator(rows):
            for row in rows:
                cid = row["camera_id"]
                path = f"/api/field/{cid}/focus/{row['latest_clip']['id']}"
                response = client.get(path, headers={"Range": "bytes=0-31"})
                assert response.status_code == 206 and b"ftyp" in response.content
                assert row["preview_at"] and row["preview_configured"]
            smoke(desk, home, len(rows), focus=True)
            if args.qualify:
                measure("desktop-endurance.py", "watch", "--seconds", str(watch_seconds), "--interval", "1")
                measure("desktop-qualify.py", "assess", "--probe", str(folder / "probe.json"),
                        "--watch", str(folder / "watch.json"))

        check(client, sources, args, operator=operator)
    verify = runpy.run_path(str(ROOT / "scripts/field-verify.py"))["verify"]
    report = verify(home)
    (home / "verified.json").write_text(json.dumps(report, indent=2))
    print("Verified", report["totals"], report.get("timing"), flush=True)
    assert all(row["dimensions"] == [args.width, args.width * 9 // 16] for row in report["cameras"].values())
    assert not report["media_issues"] and not report["totals"].get("gaps")
    if args.analysis:
        assert report["totals"]["packets"] == report["totals"]["frames"]
    if args.distinct_sources and not args.fault:
        verify_pictures(home)


def original_clips():
    """Re-analyze only the original, unchanged 90 s and 180 s fixture archives."""
    source = ROOT / "output/hsr-mixed-upgrade/originals"
    home = ROOT / "output/field-pilots" / str(uuid4())
    home.mkdir(parents=True)
    print("Isolated clip replay:", home, flush=True)
    for name in ["cameras.json", "hsr.json"]:
        shutil.copyfile(source / name, home / name)
    shutil.copytree(source / "recordings", home / "recordings", copy_function=shutil.copy2)
    for i, seconds in enumerate([90, 180], 1):
        original = ROOT / f"output/vision/road-traffic-demo/road-traffic-demo-first-{seconds}-seconds.mp4"
        media, = (home / "recordings" / f"cam{i:02}").glob("*/segment-*.mp4")
        assert digest(media) == digest(original)
    with running(home) as (client, desk):
        start = time.monotonic()
        client.post("/api/field/control", json={"camera_id": "all", "action": "analyze"}).raise_for_status()
        smoke(desk, home, 2, focus=False)
        while time.monotonic() - start < 1500:
            data = client.get("/api/field").raise_for_status().json()
            rows = [c["analysis"] for c in data["cameras"]]
            if any(r["failed"] for r in rows):
                raise RuntimeError("Analysis failed")
            if len(rows) == 2 and all(r["frames"] and not r["pending"] and r["enabled"] for r in rows):
                break
            time.sleep(.5)
        else:
            raise TimeoutError("Original clips did not finish")
        print("Drain including startup", round(time.monotonic() - start, 2), "s", flush=True)
        (home / "dashboard.json").write_text(json.dumps(data, indent=2))
        for cid in ("cam01", "cam02"):
            name = cid + "-evidence.ndjson"
            media = client.get(f"/api/field/{cid}/export").raise_for_status().content
            (home / name).write_bytes(media)
            old, new = json.loads((source / name).read_bytes()), json.loads(media)
            assert old["sha"] == new["sha"] and new["state"] == "done"
            before, after = old["result"], new["result"]
            for key in ("profile", "frames", "tracks", "counts", "events", "gate_events", "tracks_detail",
                        "movements", "movement_counts", "movement_quality"):
                assert before[key] == after[key], (cid, key)
            print("Parity", cid, after["frames"], after["counts"], len(after["events"]), flush=True)
        z = home / "pilot-hsr.zip"
        z.write_bytes(client.get("/api/field/hsr/package?media=true").raise_for_status().content)
        with ZipFile(z) as archive:
            assert archive.testzip() is None and json.loads(archive.read("manifest.json"))["raw_video_files"] == 2
        print("Clip evidence and ZIP verified", flush=True)


if __name__ == "__main__":
    original_clips()
