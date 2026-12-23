"""Compare ordered field profiles on local MP4s, with no dashboard, cameras or production writes.

Run from the repo root via the vision-openvino venv. The compact-cuda detector
uses a separate vision-gpu process. All profiles require the local UVH CUDA
runtime. --dry-run verifies inputs and shows the schedule only.
"""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from hashlib import file_digest, sha256
import json
import math
import os
from pathlib import Path
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import NamedTuple
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "vision")]

from study_classification.recording_uvh26 import UVH26_MODEL
from backend.src.traffic_api.field_movements import example_geometry
from backend.src.traffic_api.field_profile import DEFAULT_BATCH_SIZE, DEFAULT_COMPACT_PREPARE, DEFAULT_REQUESTS
from backend.src.traffic_api.process_job import ProcessJob
from backend.src.traffic_api.python_runtime import environment_python, python_command
from vision.field_state import LABELS, counting_line
from vision.field_worker import load_engine, local_segment


class Profile(NamedTuple):
    batch_size: int
    requests: int
    crossing_review: bool = False
    compact_prepare: bool = False
    detector_backend: str = "openvino"


PROFILES = {
    "default": Profile(DEFAULT_BATCH_SIZE, DEFAULT_REQUESTS, compact_prepare=DEFAULT_COMPACT_PREPARE),
    "previous": Profile(1, 2),
    "single": Profile(1, 1),
    "four": Profile(4, 1),
    "async-four": Profile(4, 2),
    "async-four-review": Profile(4, 2, crossing_review=True),
    "compact": Profile(1, 2, compact_prepare=True),
    "compact-cuda": Profile(1, 1, compact_prepare=True, detector_backend="cuda"),
}
ALIASES = {"async": "previous", "compact-three": "default"}
DEFAULT_INPUTS = [
    ROOT / "output/vision/road-traffic-demo" / f"road-traffic-demo-first-{seconds}-seconds.mp4"
    for seconds in (90, 180)
]
STAGES = (
    "wall_ms",
    "frames_per_second",
    "decode_wait_ms",
    "preprocess_ms",
    "forward_ms",
    "postprocess_ms",
    "tracking_ms",
    "uvh_ms",
    "uvh_wait_ms",
    "uvh_batches",
    "uvh_bytes",
    "review_samples",
    "review_redecoded",
    "review_decode_ms",
    "review_eligible",
)


def profile_options(profile):
    options = PROFILES[ALIASES.get(profile, profile)]._asdict()
    if not options["compact_prepare"]:
        del options["compact_prepare"]
    if options["detector_backend"] == "openvino":
        del options["detector_backend"]
    return options


def runtime_for(name):
    profile = PROFILES[ALIASES.get(name, name)]
    return "vision-gpu" if profile.detector_backend == "cuda" else "vision-openvino"


def require_runtime(runtime):
    if Path(sys.prefix).resolve() != (ROOT / runtime / ".venv").resolve():
        raise RuntimeError(f"Run this stage in {runtime}/.venv. Detector backends cannot share an environment.")


def fingerprint(payload):
    return sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()


def digest(path):
    with path.open("rb") as fp:
        return file_digest(fp, "sha256").hexdigest()


def inspect_clip(filename):
    import av

    path = local_segment(str(Path(filename).absolute()))
    with av.open(str(path), options={"protocol_whitelist": "file", "enable_drefs": "0"}) as media:
        stream = media.streams.video[0]
        elapsed = (
            float(stream.duration * stream.time_base)
            if stream.duration and stream.time_base
            else media.duration / av.time_base
            if media.duration
            else None
        )
        if elapsed is None or not math.isfinite(elapsed) or not 0 < elapsed <= 86400:
            raise ValueError("Clip requires a positive known duration up to 24 hours")
        descriptor = dict(
            name=path.name,
            sha256=digest(path),
            duration_seconds=elapsed,
            declared_frames=stream.frames or None,
            dimensions=[stream.width, stream.height],
            frame_rate=float(stream.average_rate) if stream.average_rate else None,
        )
    return path, descriptor


class TrackingHash:
    """Fingerprint every ordered object, lifecycle transition and native clock in source order."""

    def __init__(self):
        self.value = sha256()
        self.frames = 0
        self.seconds = 0.0

    def record(self, metadata):
        began = perf_counter()
        self.frames += 1
        if metadata["frame_id"] != self.frames:
            raise ValueError("Nonsequential frame output")

        def local_id(identity):
            prefix, _, number = identity.rpartition(":")
            if prefix != metadata["session_id"] or not number.isdecimal():
                raise ValueError("Track identity outside the expected session")
            return int(number)

        timing = metadata["source_time"]
        track = metadata["tracking"]
        payload = dict(
            frame_id=self.frames,
            pts=timing["pts"],
            time_base=timing["time_base"],
            width=metadata["width"],
            height=metadata["height"],
            objects=[dict(row, track_id=local_id(row["track_id"])) for row in metadata["objects"]],
            tracking=dict(track, ended_ids=[local_id(k) for k in track["ended_ids"]]),
        )
        self.value.update(bytes.fromhex(fingerprint(payload)))
        self.seconds += perf_counter() - began


def run_clip(engine, path, info, line, survey=None):
    observed = TrackingHash()
    analyze = engine.analyze
    submit = engine.submit
    samples = sha256()
    sample_count = 0

    def submitted(images):
        nonlocal sample_count
        for _, frame_id, elapsed, _, _ in images:
            samples.update(bytes.fromhex(fingerprint([frame_id, elapsed])))
            sample_count += 1
        return submit(images)

    def traced(*args, **kwargs):
        result = analyze(*args, **kwargs)
        observed.record(result.metadata)
        return result

    engine.analyze = traced
    engine.submit = submitted
    try:
        started = perf_counter()
        result = engine.process(
            dict(
                camera_id="cam01",
                epoch=str(uuid4()),
                sequence=0,
                duration_seconds=info["duration_seconds"],
                path=str(path),
                sha256=info["sha256"],
                line=line,
                **({"movement": survey} if survey else {}),
            )
        )
        wall = perf_counter() - started
    finally:
        engine.analyze = analyze
        engine.submit = submit
    if sample_count != result["uvh_samples"]:
        raise ValueError("UVH sample count disagrees with the ordered field submissions")
    if observed.frames != result["frames"] or (
        info["declared_frames"] is not None and observed.frames != info["declared_frames"]
    ):
        raise ValueError("Missing or unexpected decoded frames")
    tracks = sorted(result["tracks_detail"], key=lambda row: row["track_id"])
    actual = Counter(t["study_class"] for t in tracks)
    if len(tracks) != result["tracks"] or actual != Counter(result["counts"]):
        raise ValueError("Per-track class totals disagree")
    ids = {t["track_id"]: t for t in tracks}
    events = result["events"]
    event_keys = {(e["track_id"], e["crossing_index"]) for e in events}
    counts = Counter(e["study_class"] for e in events)
    if (
        len(ids) != len(tracks)
        or len(event_keys) != len(events)
        or len(events) != result["crossings"]
        or counts != Counter(result["crossing_counts"])
        or any(e["study_class"] != ids[e["track_id"]]["study_class"] for e in events)
    ):
        raise ValueError("Unreconciled crossing records")
    reasons = Counter(t["reason"] for t in tracks)
    indicators = result.get("telemetry", {})
    metrics = {name: indicators.get(name) for name in STAGES}
    decisions = [(t["track_id"], t["study_class"], t["reason"], t["supporting_views"]) for t in tracks]
    candidates = result.get("review_candidates", [])
    movements = result.get("movements", [])
    if survey and (
        Counter(m["study_class"] for m in movements) != Counter(result["movement_counts"])
        or any(m["study_class"] != ids[m["track_id"]]["study_class"] for m in movements)
    ):
        raise ValueError("Unreconciled movement classes")
    return dict(
        effective_profile=result["profile"],
        survey=survey,
        movement_counts=result.get("movement_counts"),
        movement_quality=result.get("movement_quality"),
        movements_sha256=fingerprint(movements),
        gate_events_sha256=fingerprint(result.get("gate_events", [])),
        frames=observed.frames,
        elapsed_seconds=round(wall, 6),
        fps=round(observed.frames / wall, 5),
        tracking_hash_seconds=round(observed.seconds, 6),
        tracking_sha256=observed.value.hexdigest(),
        decision_sha256=fingerprint(decisions),
        crossings_sha256=fingerprint(events),
        tracks=len(tracks),
        class_counts={k: actual[k] for k in LABELS},
        reasons=dict(reasons),
        unknown_reasons=dict(Counter(t["reason"] for t in tracks if t["study_class"] == "UNKNOWN")),
        crossings=len(events),
        crossing_counts={k: counts[k] for k in LABELS},
        review_candidates=len(candidates),
        review_sha256=fingerprint(candidates),
        uvh_samples=result["uvh_samples"],
        uvh_frames_sha256=samples.hexdigest(),
        policy_id=result["policy_id"],
        policy_sha256=result["policy_sha256"],
        telemetry=metrics,
        missing_metrics=[key for key, value in metrics.items() if value is None],
    )


def compare(results):
    """Use default from the same repeat and also detect nondeterminism across repeats."""
    reference = {(r["repeat"], r["input_index"]): r for r in results if r["profile"] == "default"}
    first = {}
    for r in results:
        base = reference[r["repeat"], r["input_index"]]
        keys = (
            "frames",
            "tracking_sha256",
            "decision_sha256",
            "crossings_sha256",
            "class_counts",
            "reasons",
            "crossing_counts",
            "policy_sha256",
            "uvh_samples",
            "uvh_frames_sha256",
        )
        if base.get("survey") or r.get("survey"):
            keys += ("survey", "movement_counts", "movement_quality", "movements_sha256", "gate_events_sha256")
        r["parity"] = {k: r[k] == base[k] for k in keys}
        r["matches_default"] = all(r["parity"].values())
        prior = first.setdefault((r["profile"], r["input_index"]), r)
        r["repeatable"] = all(r[k] == prior[k] for k in (*keys, "review_sha256"))
        r["fps_change_percent"] = round((r["fps"] / base["fps"] - 1) * 100, 3)
    totals = []
    for profile, index in sorted(first):
        runs = [r for r in results if r["profile"] == profile and r["input_index"] == index]
        totals.append(
            dict(
                profile=profile,
                input_index=index,
                runs=len(runs),
                median_fps=median(r["fps"] for r in runs),
                median_paired_change_percent=median(r["fps_change_percent"] for r in runs),
                matches_default=all(r["matches_default"] for r in runs),
                repeatable=all(r["repeatable"] for r in runs),
            )
        )
    return totals


def run_profile(name, clips, line, hsr):
    runtime = runtime_for(name)
    require_runtime(runtime)
    options = profile_options(name)
    runs = []
    started = perf_counter()
    # The report retains the historical omission for noncompact wire profiles.
    # Explicitly disable preparation in the engine for these comparison runs.
    with closing(load_engine(**{"compact_prepare": False, **options})) as engine:
        load_seconds = round(perf_counter() - started, 6)
        for index, (path, info) in enumerate(clips):
            survey = example_geometry("TMC" if index % 2 == 0 else "OD") if hsr else None
            metrics = run_clip(engine, path, info, line, survey)
            if metrics["effective_profile"] != options:
                raise RuntimeError("Field worker returned a different inference profile")
            print(f"  {info['name']} {metrics['fps']:.2f} FPS", file=sys.stderr, flush=True)
            runs.append(metrics)
    return dict(
        runtime=runtime, profile=name, load_seconds=load_seconds,
        inputs=[info["sha256"] for _, info in clips], runs=runs,
    )


def cuda_command():
    venv = ROOT / "vision-gpu/.venv"
    if not (venv / "pyvenv.cfg").is_file():
        raise RuntimeError("Install vision-gpu/.venv before requesting compact-cuda.")
    return python_command(environment_python(venv), [str(Path(__file__).resolve()), "--isolated-cuda"])


def cuda_child(reader, writer):
    """Accept only the fixed GPU profile in this process. Recheck the local files."""
    require_runtime("vision-gpu")
    request = json.load(reader)
    counting_line(request["line"])
    clips = [inspect_clip(name) for name in request["paths"]]
    if not clips or [info["sha256"] for _, info in clips] != request["inputs"]:
        raise ValueError("The requested CUDA comparison inputs changed")
    result = run_profile("compact-cuda", clips, request["line"], request["hsr"])
    json.dump(result, writer, allow_nan=False)
    writer.flush()


def isolated_cuda(clips, line, hsr):
    # Keep the two conflicting ONNX Runtime distributions out of each other's
    # import paths, including on a reverse-order repeat that starts on CUDA.
    request = dict(
        paths=[str(path) for path, _ in clips], inputs=[info["sha256"] for _, info in clips],
        line=line, hsr=hsr,
    )
    with subprocess.Popen(
        cuda_command(), cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        env=dict(os.environ, PYTHONUTF8="1"), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as process:
        try:
            with closing(ProcessJob(process)):
                raw, _ = process.communicate(json.dumps(request, allow_nan=False).encode("utf-8"))
        except BaseException:
            process.kill()
            raise
        if process.returncode:
            raise RuntimeError("Isolated CUDA field comparison failed. CPU fallback is disabled.")
    response = json.loads(raw)
    if (
        response.get("profile") != "compact-cuda"
        or response.get("runtime") != "vision-gpu"
        or response.get("inputs") != request["inputs"]
        or len(response["runs"]) != len(clips)
        or any(row["effective_profile"] != profile_options("compact-cuda") for row in response["runs"])
    ):
        raise RuntimeError("Isolated CUDA comparison returned inconsistent inputs or settings")
    return response


def cli(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--profiles",
        nargs="+",
        default=["default", "previous"],
        help="Compare default (three CPU requests and compact preparation) with previous (two without "
        "compact preparation), single, compact (two with preparation), compact-cuda (GPU FP32), four, "
        "async-four or async-four-review. Aliases are compact-three for default and async for previous.",
    )
    parser.add_argument(
        "--input",
        nargs="+",
        action="extend",
        type=Path,
        help="Local MP4 paths, defaults to the 90s and 180s demos",
    )
    parser.add_argument(
        "--line", type=float, nargs=4, default=[0.03, 0.5, 0.97, 0.5], metavar=("X1", "Y1", "X2", "Y2")
    )
    parser.add_argument(
        "--hsr", action="store_true", help="Alternate example turning and weaving geometry on each input"
    )
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument(
        "--output", type=Path, help="New JSON path, defaults to output/field-comparisons/<UUID>.json"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect inputs and show the run order without loading detectors",
    )
    args = parser.parse_args(argv)
    profiles = [ALIASES.get(p, p) for name in args.profiles for p in name.split(",")]
    if "default" not in profiles or len(set(profiles)) != len(profiles) or not set(profiles) <= set(PROFILES):
        parser.error(
            "Use distinct profiles including default from "
            + ", ".join(PROFILES)
            + ". compact-three aliases default and async aliases previous. Use default,previous for a paired run."
        )
    if not 1 <= args.repeats <= 20:
        parser.error("Use 1 to 20 repeats")
    counting_line(args.line)
    clips = [inspect_clip(name) for name in (args.input or DEFAULT_INPUTS)]
    schedule = [profiles if i % 2 == 0 else profiles[::-1] for i in range(args.repeats)]
    plan = dict(
        schedule=schedule,
        profiles={p: profile_options(p) for p in profiles},
        runtimes={p: runtime_for(p) for p in profiles},
        hsr=args.hsr,
        inputs=[data for _, data in clips],
        line=args.line,
    )
    if args.dry_run:
        print(json.dumps(plan, indent=2))
        return
    require_runtime("vision-openvino")
    if "compact-cuda" in profiles:
        cuda_command()  # Fail before running any CPU repetitions if GPU tools are missing.
    output = (args.output or ROOT / "output/field-comparisons" / f"{uuid4()}.json").absolute()
    if output.suffix.lower() != ".json" or output.exists() or output.resolve() != output:
        parser.error("Choose a new local JSON file without links")
    output.parent.mkdir(parents=True, exist_ok=True)
    print(f"Field comparison output {output}", flush=True)
    code = [
        "field_worker.py",
        "field_state.py",
        "field_movements.py",
        "field_inference.py",
        "field_review.py",
        "worker.py",
        "live_uvh.py",
        "live_uvh_child.py",
        "motion_tracker.py",
        "openvino_runtime.py",
        "onnx_runtime.py",
        "async_inference.py",
    ]
    report = dict(
        schema=1,
        utc=datetime.now(timezone.utc).isoformat(),
        **plan,
        code_sha256={p: digest(ROOT / "vision" / p) for p in code},
        profile_defaults_sha256=digest(ROOT / "backend/src/traffic_api/field_profile.py"),
        geometry_sha256=digest(ROOT / "backend/src/traffic_api/field_movements.py"),
        comparison_script_sha256=digest(Path(__file__)),
        detector_file_sha256=digest(ROOT / "models/weights/yolov8n.onnx"),
        classifier=UVH26_MODEL,
        scope="Independent whole-clip field replays. Each run starts with fresh tracking state. No concurrent RTSP or dashboard.",
        timing="Clip FPS includes frame hashing, both file integrity checks, decode, detection, tracking, UVH and review. Model startup is separate. CPU requests overlap. UVH time includes IPC.",
        missing_labels="No human-labeled reference supplied. Accuracy and identity-switch metrics are unavailable.",
        unavailable_metrics=[
            "precision",
            "recall",
            "IDF1",
            "GPU_only_kernel_ms",
            "end_to_end_capture_latency",
        ],
        models=[],
        runs=[],
    )
    os.environ.update(YOLO_AUTOINSTALL="false", HF_HUB_OFFLINE="1")
    with TemporaryDirectory() as temp:
        os.environ["YOLO_CONFIG_DIR"] = temp
        for repeat, order in enumerate(schedule, 1):
            for name in order:
                print(f"Repeat {repeat} / {name}", file=sys.stderr, flush=True)
                trial = (
                    isolated_cuda(clips, args.line, args.hsr) if runtime_for(name) == "vision-gpu"
                    else run_profile(name, clips, args.line, args.hsr)
                )
                report["models"].append(dict(
                    profile=name, repeat=repeat, runtime=trial["runtime"], load_seconds=trial["load_seconds"]
                ))
                for index, metrics in enumerate(trial["runs"]):
                    report["runs"].append(dict(repeat=repeat, profile=name, input_index=index, **metrics))
    report["summary"] = compare(report["runs"])
    report["all_parity_checks_passed"] = all(
        r["matches_default"] and r["repeatable"] for r in report["summary"]
    )
    with output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write("\n")
    if not report["all_parity_checks_passed"]:
        raise SystemExit("Profile drift detected, inspect JSON before promotion.")


if __name__ == "__main__":
    if sys.argv[1:] == ["--isolated-cuda"]:
        protocol = sys.stdout
        sys.stdout = sys.stderr
        cuda_child(sys.stdin, protocol)
    else:
        cli()
