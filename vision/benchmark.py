"""Reproducible, offline CPU benchmark for the local OTVision detector.

Each CPU profile runs in a fresh process so ORT thread pools from one profile
cannot affect another. No network access or camera/RTSP source is used.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
from datetime import datetime, timezone
from itertools import count
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_INPUT = ROOT / "third_party" / "OTVision" / "tests" / "data" / "detect" / "Testvideo_Cars-Truck_FR20_2020-01-01_00-00-00.mp4"
DEFAULT_WEIGHTS = ROOT / "models" / "weights" / "yolov8n.onnx"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def summarize(values: list[float]) -> dict[str, float]:
    ordered = sorted(values)
    def percentile(p: float) -> float:
        index = min(len(ordered) - 1, max(0, round((len(ordered) - 1) * p)))
        return round(ordered[index], 3)
    return {
        "mean_ms": round(sum(values) / len(values), 3),
        "median_ms": percentile(0.5),
        "p90_ms": percentile(0.9),
        "min_ms": round(ordered[0], 3),
        "max_ms": round(ordered[-1], 3),
        "throughput_fps": round(1000 * len(values) / sum(values), 3),
    }


def _decode_samples(path: Path, limit: int) -> tuple[list[object], int, int, float]:
    import av

    frames = []
    with av.open(str(path), mode="r") as container:
        if not container.streams.video:
            raise RuntimeError("Input file contains no video stream")
        stream = container.streams.video[0]
        fps = float(stream.average_rate or 0)
        stride = max(1, round(fps / 5)) if fps > 0 else 1
        width, height = int(stream.codec_context.width), int(stream.codec_context.height)
        for index, frame in enumerate(container.decode(stream)):
            if index % stride == 0:
                frames.append(frame.to_ndarray(format="bgr24"))
                if len(frames) >= limit:
                    break
    if not frames:
        raise RuntimeError("Input file produced no decoded frames")
    return frames, width, height, fps


def run_profile(args: argparse.Namespace) -> dict[str, object]:
    # Set CPU-only controls before importing OTVision/torch/Ultralytics.
    os.environ["CUDA_VISIBLE_DEVICES"] = ""
    os.environ["YOLO_AUTOINSTALL"] = "false"
    os.environ["YOLO_CONFIG_DIR"] = str(ROOT / "data" / "runtime" / "ultralytics")
    sys.path.insert(0, str(ROOT / "vision"))
    import cv2
    from worker import CapturedFrame, _load_otvision, process_frame, analyze_frame, encode_analyzed_frame

    cv2.setNumThreads(1)
    frames, width, height, source_fps = _decode_samples(args.input_file, max(1, args.samples))
    with contextlib.redirect_stdout(sys.stderr):
        detector, trackers, runtime = _load_otvision(args.weights, cpu_threads=args._profile_thread,
                                                    device=args.device, engine=args.engine)
    cv2.setNumThreads(args.opencv_threads)
    import onnxruntime as ort

    all_frames = frames
    timings: list[float] = []
    signatures: list[list[dict[str, object]]] = []
    jpeg_hashes: list[str] = []
    iteration_count = args.warmup + args.samples
    ids = count(1)
    # Repeat the small bundled clip as needed to provide a stable sample count.
    # Frame pixels stay in memory; no image output is serialized.
    for i in range(args.warmup):
        image = all_frames[i % len(all_frames)]
        captured = CapturedFrame(i + 1, datetime.fromtimestamp(i/5, timezone.utc), image)
        process_frame(captured, detector, trackers, ids, "benchmark")
    def collect(result):
        timings.append(result['inference_ms'])
        signatures.append([
            {"label": obj["label"], "confidence": obj["confidence"], "box": obj["box"], "track_id":obj['track_id']}
            for obj in result["objects"]
        ])
        jpeg_hashes.append(hashlib.sha256(result['image_jpeg_base64'].encode('ascii')).hexdigest())
    run_started = time.perf_counter()
    publisher = None
    if args.pipelined_output:
        from frame_publisher import FramePublisher
        publisher = FramePublisher(encode_analyzed_frame, collect)
    try:
        for i in range(args.warmup, iteration_count):
            captured = CapturedFrame(i+1, datetime.fromtimestamp(i/5, timezone.utc), all_frames[i % len(all_frames)])
            if publisher is not None:
                publisher.submit(analyze_frame(captured, detector, trackers, ids, "benchmark"))
            else:
                collect(process_frame(captured, detector, trackers, ids, "benchmark"))
        if publisher is not None:
            publisher.close()
    except BaseException:
        if publisher is not None:
            publisher.abort()
        raise
    wall_seconds = time.perf_counter() - run_started
    summary = summarize(timings)
    # Overlapped latencies cannot be summed to derive throughput. Count actual
    # completed results over the whole measured window, including final drain.
    summary['throughput_fps'] = round(len(timings) / wall_seconds, 3)
    return {
        "cpu_threads": args._profile_thread,
        'opencv_threads':args.opencv_threads, 'pipelined_output':args.pipelined_output,
        "warmup_frames": args.warmup,
        "sample_count": len(timings),
        "sample_frame_count": len(frames),
        "latency_ms": [round(value, 3) for value in timings],
        "summary": summary,
        "measured_wall_seconds": round(wall_seconds, 3),
        "detections": signatures,
        'jpeg_sha256':jpeg_hashes,
        "runtime": runtime,
        "onnxruntime": ort.__version__,
        "providers_available": ort.get_available_providers(),
        "opencv": cv2.__version__,
        "video": {"width": width, "height": height, "source_fps": source_fps},
    }


def run_child(input_file: Path, weights: Path, threads: int, warmup: int, samples: int, device: str = 'cpu', engine: str = 'onnxruntime', opencv_threads: int = 1, pipelined_output: bool = False) -> dict[str, object]:
    command = [
        sys.executable, str(Path(__file__).resolve()), "--_profile-thread", str(threads),
        "--input-file", str(input_file), "--weights", str(weights),
        "--warmup", str(warmup), "--samples", str(samples),
        '--device', device,
        '--engine', engine,
        '--opencv-threads', str(opencv_threads),
    ]
    if pipelined_output:
        command.append('--pipelined-output')
    env = os.environ.copy()
    if env.get('ALAIN_PYTHON_ENV'):
        command = [sys.executable, '-I', '-S', str(ROOT/'scripts/run-python.py'),
                   '--venv', env['ALAIN_PYTHON_ENV'], '--', *command[1:]]
    env["CUDA_VISIBLE_DEVICES"] = ""
    env["YOLO_AUTOINSTALL"] = "false"
    completed = subprocess.run(command, cwd=ROOT, env=env, text=True, capture_output=True, check=False)
    if completed.returncode:
        raise RuntimeError(f"Profile {threads} failed ({completed.returncode}): {completed.stderr[-4000:]}")
    try:
        return json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Profile {threads} returned invalid JSON; stderr: {completed.stderr[-2000:]}") from exc


def quality_comparison(baseline: dict[str, object], profile: dict[str, object]) -> dict[str, object]:
    left = baseline["detections"]
    right = profile["detections"]
    if len(left) != len(right):
        return {"same_detection_count": False, "baseline_frames": len(left), "profile_frames": len(right)}
    max_conf = 0.0
    max_box = 0.0
    labels_equal = True
    track_ids_equal = True
    for a_frame, b_frame in zip(left, right):
        if len(a_frame) != len(b_frame):
            return {"same_detection_count": False, "labels_equal": False}
        for a, b in zip(a_frame, b_frame):
            labels_equal &= a["label"] == b["label"]
            track_ids_equal &= a['track_id'] == b['track_id']
            max_conf = max(max_conf, abs(float(a["confidence"]) - float(b["confidence"])))
            max_box = max(max_box, *(abs(float(x) - float(y)) for x, y in zip(a["box"], b["box"])))
    return {"same_detection_count": True, "labels_equal": labels_equal, 'track_ids_equal':track_ids_equal,
            'jpeg_hashes_equal':baseline['jpeg_sha256'] == profile['jpeg_sha256'],
            "max_confidence_delta": round(max_conf, 8), "max_normalized_box_delta": round(max_box, 8)}


def main() -> int:
    parser = argparse.ArgumentParser(description="Offline, fresh-process OTVision CPU/CUDA benchmark")
    parser.add_argument("--input-file", type=Path, default=DEFAULT_INPUT, help="Local video file only; bundled OTVision fixture is the default")
    parser.add_argument("--weights", type=Path, default=DEFAULT_WEIGHTS, help="Local ONNX weights; never downloaded")
    parser.add_argument("--cpu-threads", type=int, nargs="+")
    parser.add_argument('--device', choices=['cpu', 'cuda'], default='cpu')
    parser.add_argument('--engine', choices=['onnxruntime', 'openvino'], default='onnxruntime')
    parser.add_argument('--opencv-threads', type=int, default=1)
    parser.add_argument('--pipelined-output', action='store_true')
    parser.add_argument("--warmup", type=int, default=6)
    parser.add_argument("--samples", type=int, default=60)
    parser.add_argument("--output", type=Path, help="Optional JSON artifact path")
    parser.add_argument("--_profile-thread", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.cpu_threads is None:
        args.cpu_threads = [4] if args.device == 'cuda' or args.engine == 'openvino' else [0, 1, 2, 4, 6]
    if not 1 <= args.opencv_threads <= 8:
        parser.error('OpenCV threads must be 1..8')
    if args.engine == 'openvino' and (0 in args.cpu_threads or args._profile_thread == 0):
        parser.error('OpenVINO requires a positive CPU thread count')
    if args._profile_thread is not None:
        result = run_profile(args)
        print(json.dumps(result, separators=(",", ":"), allow_nan=False))
        return 0
    input_file, weights = args.input_file.resolve(), args.weights.resolve()
    if not input_file.is_file() or not weights.is_file():
        parser.error("input video and model weights must be existing local files")
    if args.warmup < 0 or args.samples < 1 or any(thread < 0 or thread > 16 for thread in args.cpu_threads):
        parser.error("warmup must be >= 0, samples >= 1, and CPU threads 0..16")
    profiles = []
    for threads in args.cpu_threads:
        profiles.append(run_child(input_file, weights, threads, args.warmup, args.samples, args.device, args.engine, args.opencv_threads, args.pipelined_output))
    baseline = next((item for item in profiles if item["cpu_threads"] == 0), profiles[0])
    report = {
        "benchmark": "OTVision YoloFactory/YoloDetector, ONNX FP32",
        'requested_device': args.device,
        'requested_engine': args.engine,
        "input_file": str(input_file), "input_sha256": sha256(input_file),
        "weights_file": str(weights), "weights_sha256": sha256(weights),
        "platform": platform.platform(), "processor": platform.processor(),
        "warmup_frames": args.warmup, "samples_per_profile": args.samples,
        "input_policy": "local offline file, sampled at up to 5 fps then cycled to requested count",
        "profiles": [
            {**profile, "quality_vs_baseline": quality_comparison(baseline, profile)}
            for profile in profiles
        ],
    }
    rendered = json.dumps(report, indent=2, allow_nan=False)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
