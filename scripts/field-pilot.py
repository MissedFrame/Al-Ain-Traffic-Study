"""Reproducible, loopback-only field pilot. Never opens a configured camera or production catalog."""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend/src"))
from traffic_api.field_profile import (
    DEFAULT_BATCH_SIZE, DEFAULT_REQUESTS, MAX_CAMERAS, inference_profile, scene_options, validate_options, with_profile_defaults,
)
from traffic_api.field_service import Child
from traffic_api.python_runtime import python_command

FF = ROOT / ".toolchain/ffmpeg/bin/ffmpeg.exe"
SOURCE = ROOT / "output/vision/road-traffic-demo"
BIND = 19555
RELAY = 20555


def fixture(home, duration, size, rate, source):
    base = home / f"{duration}-{size}.mp4"
    subprocess.run(
        [
            str(FF),
            "-hide_banner",
            "-nostdin",
            "-n",
            "-loglevel",
            "error",
            "-i",
            str(source),
            "-an",
            "-vf",
            f"scale={size}:-2,fps={rate}",
            "-threads",
            "3",
            "-pix_fmt",
            "yuv420p",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-g",
            str(rate),
            "-bf",
            "0",
            "-x264-params",
            "scenecut=0",
            str(base),
        ],
        check=True,
        timeout=900,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return base


class Sources:
    def __init__(self, home, count, width, shift_hours, *, normalized=False):
        self.home = home
        self.children = {}
        self.cameras = []
        self.media = {}
        if not normalized:
            for duration in (90, 180):
                path = SOURCE / f"road-traffic-demo-first-{duration}-seconds.mp4"
                self.media[duration, "main"] = fixture(home, duration, width, 25, path)
                self.media[duration, "sub"] = fixture(home, duration, 320, 5, path)
        paths = {}
        for i in range(1, count + 1):
            cid = f"cam{i:02}"
            item = dict(camera_id=cid, name=f"Simulation {i:02}", line=[0.03, 0.5, 0.97, 0.5], max_mbps=8)
            for key in ("main", "sub"):
                paths[f"{cid}/{key}"] = {"source": "publisher"}
                item[key] = f"rtsp://127.0.0.1:{BIND}/{cid}/{key}"
            self.cameras.append(item)
        server = dict(
            writeQueueSize=2048,
            rtspAddress=f"127.0.0.1:{BIND}",
            rtspTransports=["tcp"],
            rtmp=False,
            hls=False,
            webrtc=False,
            moq=False,
            srt=False,
            api=False,
            authInternalUsers=[
                dict(
                    user="any", ips=["127.0.0.1/32"], permissions=[{"action": "publish"}, {"action": "read"}]
                )
            ],
            paths=paths,
        )
        (home / "sources.yml").write_text(json.dumps(server))
        (home / "cameras.json").write_text(
            json.dumps(
                dict(
                    cameras=self.cameras,
                    relay_port=RELAY,
                    segment_seconds=3,
                    shift_hours=shift_hours,
                    reserve_gib=2,
                ),
                indent=2,
            )
        )

    def start(self):
        self.children["relay"] = Child(
            [str(ROOT / ".toolchain/mediamtx/mediamtx.exe"), "sources.yml"], self.home
        )
        time.sleep(0.6)
        if self.children["relay"].process.poll() is not None:
            raise RuntimeError("Isolated source relay failed")
        for i in range(1, len(self.cameras) + 1):
            for key in ("main", "sub"):
                self.publish(i, key)
        time.sleep(1)
        if any(c.process.poll() is not None for c in self.children.values()):
            raise RuntimeError("One of the simulated camera publishers exited")

    def publish(self, i, key):
        duration = 90 if i % 2 else 180
        # Seeking inside an endlessly looped input can compress several seconds
        # into adjacent 90 kHz ticks on wrap. Seek once, then loop from zero.
        shifted = self.home / f"source-{i:02}-{key}.mp4"
        if not shifted.exists():
            subprocess.run(
                [
                    str(FF),
                    "-hide_banner",
                    "-nostdin",
                    "-loglevel",
                    "error",
                    "-n",
                    "-ss",
                    str(3 * i),
                    "-i",
                    str(self.media[duration, key]),
                    "-map",
                    "0:v:0",
                    "-an",
                    "-c:v",
                    "copy",
                    str(shifted),
                ],
                check=True,
                timeout=120,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        self.children[i, key] = Child(
            [
                str(FF),
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-re",
                "-stream_loop",
                "-1",
                "-i",
                str(shifted),
                "-map",
                "0:v:0",
                "-c:v",
                "copy",
                "-an",
                "-f",
                "rtsp",
                "-rtsp_transport",
                "tcp",
                self.cameras[i - 1][key],
            ],
            self.home,
        )

    def close(self):
        for child in reversed(list(self.children.values())):
            child.close()
        self.children.clear()


def dashboard(home):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from traffic_api.field_api import field_router
    from traffic_api.main import require_local_camera_origin, require_camera_control

    app = FastAPI()
    app.include_router(field_router(home, require_local_camera_origin, require_camera_control))
    return TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 44111))


def check(client, sources, args, *, operator=None):
    def command(cid, action):
        response = client.post("/api/field/control", json=dict(camera_id=cid, action=action))
        assert response.status_code == 202, response.text

    def wait(predicate, timeout):
        limit = time.monotonic() + timeout
        while True:
            r = client.get("/api/field").json()
            if r["online"] and predicate(r["cameras"]):
                return r["cameras"]
            if time.monotonic() >= limit:
                raise TimeoutError(str(r))
            time.sleep(0.5)

    def trace(label, rows):
        entry = dict(label=label, at=time.time(), cameras=rows)
        with (sources.home / "observations.jsonl").open("a") as f:
            f.write(json.dumps(entry) + "\n")
        print(
            label,
            "recording",
            sum(r["state"] == "recording" for r in rows),
            "segments",
            sum(r["segments"] for r in rows),
            "pending",
            sum(r["analysis"]["pending"] for r in rows),
            flush=True,
        )

    count = len(sources.cameras)
    wait(lambda rows: len(rows) == count, 30)
    for level in args.levels:
        ids = [s["camera_id"] for s in sources.cameras[:level]]
        before = wait(lambda rows: all(not r["desired_running"] for r in rows), 30)
        if args.hsr:
            status = client.get("/api/field/hsr").json()
            assert status["schedule_ready"] and status["service_online"], status
            result = client.post("/api/field/hsr/schedule", json=dict(enabled=True))
            assert result.status_code == 200, result.text
        else:
            for cid in ids:
                command(cid, "record_analyze" if args.analysis else "record")
        active = wait(
            lambda rows: all(
                r["state"] == "recording" and r["segments"] > before[i]["segments"]
                for i, r in enumerate(rows[:level])
            ),
            60,
        )
        trace(f"{level} active", active)
        if operator is not None:
            observed = wait(lambda rows: all(r["preview"] and r.get("latest_clip") for r in rows), 40)
            operator(observed)
            closed = wait(lambda rows: all(r["state"] == "recording" for r in rows), 10)
            trace(f"{level} window closed", closed)
            continued = wait(lambda rows: all(
                r["epoch"] == closed[i]["epoch"] == observed[i]["epoch"]
                and r["segments"] > closed[i]["segments"] for i, r in enumerate(rows)
            ), 40)
            trace(f"{level} recording continued", continued)
        if args.lock_test and level == args.levels[-1]:
            from traffic_api.field_store import FieldStore
            from traffic_api.field_media_archive import iter_segments

            def counts():
                return {cid: sum(1 for _ in iter_segments(sources.home / "recordings" / cid)) for cid in ids}

            with FieldStore(sources.home).db() as writer:
                writer.execute("BEGIN IMMEDIATE")
                start_counts = counts()
                time.sleep(10)
                sealed = counts()
                if not all(sealed[cid] > start_counts[cid] for cid in ids):
                    raise RuntimeError("Capture stalled with the control database locked")
            print("10 second writer lock", start_counts, sealed, flush=True)
            active = wait(
                lambda rows: all(
                    r["epoch"] == active[i]["epoch"]
                    and r["segments"] >= sealed[r["camera_id"]]
                    and not r["error"]
                    for i, r in enumerate(rows[:level])
                ),
                30,
            )
            trace("catalog caught up", active)
        if args.fault and level == args.levels[-1]:
            old = active[level - 1]["epoch"]
            sources.children.pop((level, "main")).close()
            time.sleep(5)
            sources.publish(level, "main")
            fresh = wait(
                lambda rows: (
                    rows[level - 1]["epoch"] != old
                    and rows[level - 1]["state"] == "recording"
                    and rows[level - 1]["segments"] > active[level - 1]["segments"]
                ),
                65,
            )
            assert all(r["epoch"] == active[i]["epoch"] for i, r in enumerate(fresh[: level - 1]))
            trace("fault recovered", fresh)
        end = time.monotonic() + args.seconds
        while time.monotonic() < end:
            time.sleep(min(30, max(0, end - time.monotonic())))
            active = wait(lambda rows: all(r["state"] == "recording" for r in rows[:level]), 15)
            trace(f"{level} sampling", active)
        for i, cid in enumerate(ids):
            assert active[i]["preview"], cid
            assert client.get(f"/api/field/{cid}/preview").content.startswith(b"\xff\xd8")
        if args.hsr:
            result = client.post("/api/field/hsr/schedule", json=dict(enabled=False))
            assert result.status_code == 200, result.text
        else:
            command("all", "stop")
        finished = wait(lambda rows: all(r["state"] == "stopped" for r in rows), 40)
        trace(f"{level} stopped", finished)
        assert all(finished[i]["segments"] > before[i]["segments"] for i in range(level))
        assert all(finished[i]["segments"] == before[i]["segments"] for i in range(level, count))
    # No camera is recording now. Release only the pilot-owned publishers
    # so the remaining queue can use the workstation without 20 idle streams.
    if args.desktop:
        sources.close()
    if args.analysis:
        done = wait(
            lambda rows: all(
                not r["analysis"]["failed"]
                and r["analysis"]["pending"] == 0
                and r["analysis"]["frames"]
                and r["segments"] == finished[i]["segments"]
                for i, r in enumerate(rows)
            ),
            args.drain,
        )
        trace("analysis drained", done)
        sessions = {}
        for row in done:
            expected = {**inference_profile(args), **scene_options(row["analysis"].get("scene_profile"))}
            cid = row["camera_id"]
            assert row["analysis"]["capacity_profile"] == args.capacity_profile, cid
            assert all(row["analysis"].get(key) == value for key, value in expected.items()), cid
            from traffic_api.field_store import FieldStore

            # ASGI TestClient buffers the full HTTP response. Stream long runs from
            # the same evidence cursor to keep validation memory bounded.
            if row["segments"] > 500:
                lines = FieldStore(sources.home).evidence(cid)
            else:
                response = client.get(f"/api/field/{cid}/export")
                assert response.status_code == 200
                lines = response.text.splitlines(keepends=True)
            count = 0
            with (sources.home / f"{cid}-evidence.ndjson").open("w", encoding="utf-8") as fp:
                for line in lines:
                    record = json.loads(line)
                    out = record["result"]
                    assert record["state"] == "done" and out["camera_id"] == cid
                    assert out["profile"] == expected, (cid, record["seq"], out["profile"])
                    assert (record["epoch"], record["seq"]) == (out["epoch"], out["sequence"])
                    assert out["frames"] > 0 and sum(out["counts"].values()) == out["tracks"]
                    assert sessions.setdefault(out["session_id"], (cid, record["epoch"])) == (
                        cid,
                        record["epoch"],
                    )
                    fp.write(line)
                    count += 1
            assert count == row["segments"] and count
    if args.hsr:
        from zipfile import ZipFile

        status = client.get("/api/field/hsr").json()
        assert status["can_export"] and not status["scheduler_enabled"], status
        assert status["classification_scheme"] == "Detailed", status
        for site in status["sites"]:
            assert site["partial"] + site["complete"] > 0, site
        (sources.home / "hsr-status.json").write_text(json.dumps(status, indent=2))
        result = client.get("/api/field/hsr/package?media=true")
        assert result.status_code == 200, result.text
        output = sources.home / "pilot-hsr.zip"
        output.write_bytes(result.content)
        with ZipFile(output) as z:
            assert z.testzip() is None
            manifest = json.loads(z.read("manifest.json"))
            assert manifest["raw_video_files"] == sum(r["segments"] for r in done)
            from collections import Counter
            classes = Counter()
            with z.open("raw/video-events.ndjson") as events:
                for record in events:
                    event = json.loads(record)["event"]
                    assert event["study_class"] in status["video_classes"]
                    assert event["study_class"] == ("UNKNOWN" if event["conflict"] else event["itc_auto"])
                    classes[event["study_class"]] += 1
            print("Detailed movement classes", dict(classes), flush=True)
            print("HSR pilot", manifest["quality"], flush=True)
    print(
        "Pilot completed. Check the observed lag and coverage separately before sizing equipment.", flush=True
    )


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--batch-size",
        choices=(1, 4),
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help="UVH-26 images per inference (default %(default)s, 4 is experimental)",
    )
    parser.add_argument(
        "--requests",
        choices=(1, 2, 3),
        type=int,
        help=f"CPU detector requests (production {DEFAULT_REQUESTS}, 2 for the previous profile)",
    )
    parser.add_argument("--capacity-profile", action=argparse.BooleanOptionalAction,
                        help="Prewarm, weighted placement and checkpoint recovery (on in production)")
    parser.add_argument("--compact-prepare", action=argparse.BooleanOptionalAction,
                        help="Two preparation threads for UVH batch one (on in production)")
    parser.add_argument("--detector-backend", choices=("openvino", "cuda"), default="openvino")
    parser.add_argument("--segment-seconds", type=int, choices=range(2,61), default=3, metavar="2..60")
    parser.add_argument("--crossing-review", action="store_true")
    parser.add_argument(
        "--loopback-worker",
        action="store_true",
        help="Use the distributed stdio protocol locally, no remote transfer",
    )
    parser.add_argument(
        "--lock-test",
        action="store_true",
        help="Hold the isolated control catalog writer for ten seconds during capture",
    )
    parser.add_argument(
        "--hsr",
        action="store_true",
        help="Arm a short, isolated turning and weaving rehearsal using the owner API",
    )
    parser.add_argument("--source-port", type=int, default=BIND)
    parser.add_argument("--relay-port", type=int, default=RELAY)
    parser.add_argument("--levels", default="2,4,6,8,10")
    parser.add_argument(
        "--seconds", type=int, default=6, help="additional seconds at each level after a sealed segment"
    )
    parser.add_argument(
        "--analysis", action="store_true", help="Use the shared real UVH/CUDA worker. Requires an idle GPU."
    )
    parser.add_argument(
        "--fault", action="store_true", help="Interrupt the last main stream for five seconds at maximum load"
    )
    parser.add_argument("--drain", type=int, default=1800, help="maximum seconds for final analysis drain")
    parser.add_argument("--width", type=int, choices=(640, 1920, 2560), default=640)
    parser.add_argument("--desktop", action="store_true", help="Use the Windows recorder, private API and real WebView2 host")
    parser.add_argument("--qualify", action="store_true", help="Probe both simulated streams and observe a short desktop recording")
    parser.add_argument("--parallel-precision", action="append", default=[], metavar="CAMERA",
                        help="Overlap the production detector and downstream processing on this camera")
    parser.add_argument("--dense-precision", action="append", default=[], metavar="CAMERA",
                        help="Use the dense traffic classification and detector overlap trial")
    parser.add_argument("--overhead-consensus", action="append", default=[], metavar="CAMERA",
                        help="Try multi-view VisDrone classification for UVH-unmatched overhead vehicles")
    parser.add_argument("--overhead-precision", action="append", default=[], metavar="CAMERA",
                        help="Use the optional VisDrone overhead detector trial")
    parser.add_argument("--hsr-precision", action="append", default=[], metavar="CAMERA",
                        help="Use gate-prioritized classification on this simulated camera")
    parser.add_argument("--dense-recovery", action="append", default=[], metavar="CAMERA",
                        help="Compare extra UVH crops for a camera, e.g. cam05. Repeat for additional cameras.")
    parser.add_argument("--distinct-sources", action="store_true", help="Use the ten saved normalized Full HD inputs")
    parser.add_argument(
        "--sources-only", action="store_true", help="Serve synthetic cameras for interactive dashboard tests"
    )
    args = parser.parse_args(argv)
    options = with_profile_defaults({
        k: getattr(args, k)
        for k in ("requests", "batch_size", "capacity_profile", "compact_prepare", "detector_backend")
        if getattr(args, k) is not None
    })
    vars(args).update(options)
    try:
        validate_options(args)
    except ValueError as exc:
        parser.error(str(exc))
    if args.source_port == args.relay_port or not all(
        1024 <= p <= 65535 for p in (args.source_port, args.relay_port)
    ):
        parser.error("Source and field relays require different unprivileged ports.")
    try:
        args.levels = list(map(int, args.levels.split(",")))
    except ValueError:
        parser.error("Use comma-separated camera counts.")
    if not (
        args.levels == sorted(set(args.levels))
        and 1 <= min(args.levels) <= max(args.levels) <= MAX_CAMERAS
        and 2 <= args.seconds <= 259200
        and 1 <= args.drain <= 604800
    ):
        parser.error(f"Use increasing camera counts from 1 to {MAX_CAMERAS} and 2–259200 seconds.")
    if args.hsr and (not args.analysis or len(args.levels) != 1 or args.seconds > 600 or args.sources_only):
        parser.error("HSR rehearsal requires --analysis, one level and at most 600 seconds.")
    if args.desktop and (args.sources_only or len(args.levels) != 1):
        parser.error("The Windows pilot needs one camera count and must own its sources.")
    if args.qualify and (not args.desktop or args.width != 1920 or args.fault):
        parser.error("Qualification requires a Full HD desktop pilot without deliberate outages.")
    profiles = (args.dense_recovery + args.hsr_precision + args.parallel_precision
                + args.dense_precision + args.overhead_precision + args.overhead_consensus)
    if profiles:
        available = {f"cam{i:02}" for i in range(1, max(args.levels) + 1)}
        if not args.analysis or args.batch_size != 1 or args.detector_backend != "openvino" or args.crossing_review:
            parser.error("Camera classification trials require --analysis with OpenVINO, batch one and no crossing review.")
        if not set(profiles) <= available or len(set(profiles)) != len(profiles):
            parser.error("Specify each comparison camera once within the simulated camera range.")
    if args.distinct_sources and (args.levels != [10] or args.width != 1920):
        parser.error("Distinct inputs require --width 1920 --levels 10.")
    return args


def main():
    global BIND, RELAY
    args = parse_args()
    BIND, RELAY = args.source_port, args.relay_port
    for port in (BIND, RELAY):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", port))
    home = ROOT / "output/field-pilots" / str(uuid4())
    if home.resolve() != home or shutil.disk_usage(ROOT).free < 4 * 1024**3:
        raise RuntimeError("Use a local output folder with sufficient free space.")
    home.mkdir(parents=True)
    print("Isolated field home:", home, flush=True)
    shift = (args.seconds + 180) / 3600
    inputs = {"normalized": True} if args.distinct_sources else {}
    sources = Sources(home, max(args.levels), args.width, shift, **inputs)
    cfg = home / "cameras.json"
    settings = json.loads(cfg.read_bytes())
    if args.distinct_sources:
        from desktop_validation import attach_sources
        attach_sources(home, settings)
    settings.update(inference_profile(args))
    for camera in settings["cameras"]:
        if camera["camera_id"] in args.dense_recovery:
            camera["scene_profile"] = "dense_recovery"
        elif camera["camera_id"] in args.hsr_precision:
            camera["scene_profile"] = "hsr_precision"
        elif camera["camera_id"] in args.dense_precision:
            camera["scene_profile"] = "dense_precision"
        elif camera["camera_id"] in args.overhead_precision:
            camera["scene_profile"] = "overhead_precision"
        elif camera["camera_id"] in args.overhead_consensus:
            camera["scene_profile"] = "overhead_consensus"
        elif camera["camera_id"] in args.parallel_precision:
            camera["scene_profile"] = "parallel_precision"
    settings.update(capacity_profile=args.capacity_profile, compact_prepare=args.compact_prepare,
                    detector_backend=args.detector_backend, segment_seconds=args.segment_seconds)
    if args.hsr:
        from datetime import datetime, timedelta
        from traffic_api.hsr_project import DUBAI, ITC_CLASSES, Mapping, quarter, Project, Site, example_geometry

        start = quarter(datetime.now(DUBAI))
        sites = []
        for i, spec in enumerate(settings["cameras"]):
            site = Site(
                id=f"TEST-{i + 1}",
                name=spec["name"],
                kind="OD" if i % 2 else "TMC",
                camera_id=spec["camera_id"],
            )
            sites.append(site)
            spec.update(
                site=site.id,
                movement=example_geometry(site.kind),
                calibration_id="PILOT",
                clock_offset_ms=0,
                sync_checked_at=start.isoformat(),
                sync_uncertainty_ms=1,
            )
        monday = start.date() - timedelta(days=start.weekday())
        survey = Project(
            project_id="PILOT",
            name="Loopback simulation",
            mapping=Mapping(video_classes={key: key for key in ITC_CLASSES}),
            sites=sites,
            atc_start=monday,
            tmc_tuesday=monday + timedelta(days=1),
            calendar_confirmed=True,
            pilot_start=start,
            pilot_quarters=2,
        )
        (home / "hsr.json").write_text(survey.model_dump_json(indent=2), encoding="utf-8")
        settings.update(shift_hours=1)
    if args.loopback_worker:
        settings.update(local_worker=False, workers=[dict(worker_id="testnode", ssh_alias="loopback")])
    cfg.write_text(json.dumps(settings, indent=2))
    with ExitStack() as stack:
        stack.callback(sources.close)
        sources.start()
        if args.sources_only:
            print(
                "Simulated cameras available. Use this isolated ALAIN_FIELD_HOME. Stop with Ctrl+C.",
                flush=True,
            )
            deadline = time.monotonic() + args.seconds
            while time.monotonic() < deadline and not (home / "stop-sources").exists():
                time.sleep(0.5)
            return
        if args.desktop:
            from desktop_validation import run_live
            return run_live(home, check, sources, args)
        argv = python_command(
            ROOT / "backend/.venv/Scripts/python.exe", [str(ROOT / "scripts/field-cameras.py")]
        )
        proc = subprocess.Popen(
            argv,
            cwd=ROOT,
            env=dict(os.environ, ALAIN_FIELD_HOME=str(home)),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            with dashboard(home) as client:
                check(client, sources, args)
        finally:
            (home / "field.stop").touch()
            try:
                proc.wait(50)
            except subprocess.TimeoutExpired:
                proc.terminate()
                proc.wait(10)
            if proc.returncode:
                raise RuntimeError("Field service exited with an error")


if __name__ == "__main__":
    main()
