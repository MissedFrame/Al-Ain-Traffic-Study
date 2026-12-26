"""Private TMC detector for a verified sequence of local clips. Runs in vision-gpu."""

from datetime import datetime, timedelta, timezone
from hashlib import file_digest
from itertools import count
from pathlib import Path
import gzip
import json
import sys
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "vision")]
MODEL = ROOT / "models/weights/candidates/yolov8m-1280.onnx"
MODEL_SHA = "22bbffbdd7df8dbb4a85c766c2b1a930d94bfe93d244786e688923d9d2976ed6"


def verify(path, sha):
    with path.open("rb") as stream:
        if file_digest(stream, "sha256").hexdigest() != sha:
            raise ValueError("TMC input digest changed")


def run(manifest, output):
    import av
    from vision import worker
    from vision.field_worker import local_segment
    from vision.motion_tracker import MotionTracker

    verify(MODEL, MODEL_SHA)
    detector, _, runtime = worker._load_otvision(
        MODEL,
        cpu_threads=4,
        device="cuda",
        engine="onnxruntime",
        input_size=1280,
        tracker_profile=worker.RECORDING_TRACKER_PROFILE,
    )
    if runtime["execution_provider"] != "CUDAExecutionProvider" or runtime.get("fallback_reason"):
        raise ValueError("TMC precision detector requires the CUDA provider")
    origin = datetime(2000, 1, 1, tzinfo=timezone.utc)
    started = perf_counter()
    with gzip.open(output, "xt", encoding="utf-8", compresslevel=1) as dest:
        print(json.dumps(dict(model=MODEL_SHA, profile="tmc_precision_v1")), file=dest)
        for session in manifest:
            sid = session["session"]
            tracker = MotionTracker(
                live_continuity=True,
                protect_recent=True,
                confirmed_relative_center_limit=0.75,
                recovery_min_confidence=0.25,
            )
            ids = count(1)
            fid = 0
            last = -1
            for clip in session["clips"]:
                path = local_segment(clip["path"])
                verify(path, clip["sha"])
                with av.open(str(path)) as container:
                    video = container.streams.video[0]
                    first = None
                    n = 0
                    for frame in container.decode(video):
                        if frame.pts is None:
                            raise ValueError("Missing presentation time")
                        pts = round(frame.pts * frame.time_base * 1000000)
                        if first is None:
                            first = pts
                        us = clip["start_us"] + pts - first
                        if us <= last:
                            raise ValueError("Clock rollback")
                        n += 1
                        fid += 1
                        last = us
                        captured = worker.CapturedFrame(
                            fid, origin + timedelta(microseconds=us), frame.to_ndarray(format="bgr24")
                        )
                        result = worker.analyze_frame(captured, detector, tracker, ids, sid, annotate=False)
                        rows = [
                            [int(o["track_id"].rsplit(":", 1)[1]), o["label"], o["confirmed"], o["box"]]
                            for o in result.metadata["objects"]
                            if o["observed"]
                        ]
                        print(
                            json.dumps([sid, fid, us, rows], separators=(",", ":"), allow_nan=False),
                            file=dest,
                        )
                    if n != clip["frames"]:
                        raise ValueError("Incomplete TMC video clip")
                verify(path, clip["sha"])
                print(sid[:8], fid, round(perf_counter() - started, 1), flush=True)
                dest.flush()
    verify(MODEL, MODEL_SHA)


if __name__ == "__main__":
    run(json.loads(Path(sys.argv[1]).read_bytes()), Path(sys.argv[2]))
