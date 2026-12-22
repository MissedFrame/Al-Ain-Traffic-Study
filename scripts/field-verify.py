"""Audit one local simulated field run against its sealed media and provisional results."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from hashlib import file_digest
from itertools import batched
from math import ceil
import json
from pathlib import Path
import sys
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend/src"))
from traffic_api.field_media_archive import inspect_h264, iter_segments, iter_gaps
from traffic_api.field_store import FieldStore, load_config


def inspect_media(row):
    with Path(row["path"]).open("rb") as media:
        if file_digest(media, "sha256").hexdigest() != row["sha256"]:
            raise ValueError("Archived segment digest mismatch")
    stream, _, pts, damaged = inspect_h264(
        str(ROOT / ".toolchain/ffmpeg/bin/ffprobe.exe"), row["path"], timeout=90
    )
    # Only the simulator has a guaranteed 25 FPS input. Do not apply this
    # threshold to production cameras that may legitimately vary their rate.
    long_intervals = sum(b - a > 1.5 / 25 for a, b in zip(pts, pts[1:]))
    return (stream["width"], stream["height"]), len(pts), damaged, long_intervals


def checked_media(pool, directory):
    # Avoid scheduling a whole multi-day archive into the executor at once.
    for batch in batched(iter_segments(directory), 64):
        yield from zip(batch, pool.map(inspect_media, batch), strict=True)


def percentiles(values):
    samples = sorted(values)
    return (
        {f"p{p}": round(samples[ceil(len(samples) * p / 100) - 1], 3) for p in (50, 95, 99, 100)}
        if samples
        else {}
    )


def verify(home):
    config = load_config(home)
    if config.archive or not all(c.main.startswith("rtsp://127.0.0.1:") for c in config.cameras):
        raise ValueError("Verify isolated simulation folders only")
    store = FieldStore(home)
    observations = home / "observations.jsonl"
    trace = (
        [json.loads(line) for line in observations.read_text().splitlines()] if observations.is_file() else []
    )
    report = {"pilot": home.name, "cameras": {}, "totals": {}, "stages": [], "media_issues": []}
    from traffic_api.field_profile import inference_profile, scene_options
    report["profile"] = dict(**inference_profile(config), nodes=len(config.workers) + int(config.local_worker))
    if config.capacity_profile:
        report["capacity_profile"] = True
    sessions = set()
    delays = []
    first_delays = []
    rates = {}
    workers = Counter()
    earliest = float("inf")
    totals = Counter()
    for sample in trace:
        if sample["label"].endswith(" stopped"):
            report["stages"].append(
                dict(
                    level=int(sample["label"].split()[0]),
                    segments=sum(c["segments"] for c in sample["cameras"]),
                    pending=sum(c["analysis"]["pending"] for c in sample["cameras"]),
                    gaps=sum(c["gaps"] for c in sample["cameras"]),
                )
            )
    with ThreadPoolExecutor(max_workers=3) as pool:
        for camera in config.cameras:
            cid = camera.camera_id
            expected = {**inference_profile(config), **scene_options(camera.scene_profile)}
            counts = Counter()
            previous = None
            previous_end = None
            latency = []
            first_latency = []
            gaps = list(iter_gaps(home / "recordings" / cid))
            size = set()
            for (row, (resolution, packets, damaged, long_intervals)), line in zip(
                checked_media(pool, home / "recordings" / cid), store.evidence(cid), strict=True
            ):
                data = json.loads(line)
                if (data["camera"], data["epoch"], data["seq"], data["sha"]) != (
                    cid,
                    row["epoch"],
                    row["sequence"],
                    row["sha256"],
                ) or data["state"] not in ("done", "queued"):
                    raise ValueError("Catalog and queue disagree")
                earliest = min(earliest, datetime.fromisoformat(data["started"]).timestamp())
                clock_issue = long_intervals > 0 or abs(packets - 25 * data["seconds"]) > 1.1
                if clock_issue:
                    counts["clock_anomalies"] += 1
                if damaged:
                    counts["decode_errors"] += 1
                if (damaged or clock_issue) and len(report["media_issues"]) < 100:
                    report["media_issues"].append(dict(
                        camera=cid, epoch=row["epoch"], sequence=row["sequence"],
                        decode_error=damaged, clock_anomaly=clock_issue, long_intervals=long_intervals,
                    ))
                counts["segments"] += 1
                counts["packets"] += packets
                counts["seconds"] += data["seconds"]
                size.add(resolution)
                result = data["result"]
                if data["state"] == "queued":
                    counts["pending"] += 1
                    continue
                if (
                    result["frames"] != packets
                    or result["camera_id"] != cid
                    or result["epoch"] != data["epoch"]
                    or result["sequence"] != data["seq"]
                ):
                    raise ValueError("Worker frame count or identity mismatch")
                sid = result["session_id"]
                start = datetime.fromisoformat(data["started"]).timestamp()
                end = start + data["seconds"]
                if sid == previous and (data["discontinuity"] or abs(start - previous_end) > 0.002):
                    raise ValueError("Session continued over a clock gap")
                previous_end = end
                if result.get("completed_at"):
                    latency.append(result["completed_at"] - end)
                    first_latency.append(result["completed_at"] - start)
                    first_delays.append(first_latency[-1])
                    if latency[-1] < -1.0:
                        counts["negative_clock_delays"] += 1
                    delays.append(latency[-1])
                workers[result.get("worker_id", "legacy")] += 1
                for key, value in result.get("telemetry", {}).items():
                    if key.endswith("_ms") or key == "frames_per_second":
                        rates.setdefault(key, []).append(value)
                counts["review_candidates"] += len(result.get("review_candidates", []))
                if sid != previous:
                    if sid in sessions:
                        raise ValueError("Duplicate tracker session")
                    sessions.add(sid)
                    counts["sessions"] += 1
                    tracks = {}
                    events = set()
                    frames = 0
                    previous = sid
                    old_epoch = data["epoch"]
                    expected_seq = data["seq"]
                if old_epoch != data["epoch"] or expected_seq != data["seq"]:
                    raise ValueError("Tracker spanned a discontinuity")
                expected_seq += 1
                frames += packets
                counts["frames"] += packets
                counts["uvh_samples"] += result["uvh_samples"]
                for track in result["tracks_detail"]:
                    tid = track["track_id"]
                    if tid in tracks:
                        counts[tracks[tid]] -= 1
                    else:
                        counts["tracks"] += 1
                    tracks[tid] = track["study_class"]
                    counts[tracks[tid]] += 1
                for e in result["events"]:
                    key = (e["track_id"], e["crossing_index"])
                    if key in events or e["track_id"] not in tracks:
                        raise ValueError("Duplicate or orphan event")
                    events.add(key)
                    counts["crossings"] += 1
                if (
                    frames != result["session_frames"]
                    or Counter(tracks.values()) != Counter(result["counts"])
                    or len(tracks) != result["tracks"]
                    or (
                        camera.line
                        and (
                            len(events) != result["crossings"]
                            or Counter(tracks[key] for key, _ in events) != Counter(result["crossing_counts"])
                        )
                    )
                ):
                    raise ValueError("Track revisions disagree with the session totals")
            if len(size) > 1 or (not size and not gaps) or (
                trace
                and counts["segments"]
                != next(c for c in trace[-1]["cameras"] if c["camera_id"] == cid)["segments"]
            ):
                raise ValueError("Camera dimensions or total segment count changed")
            counts["gaps"] = len(gaps)
            report["cameras"][cid] = dict(
                counts,
                profile=expected,
                dimensions=list(size.pop()) if size else None,
                delay_from_estimated_end_s=percentiles(latency),
                delay_from_estimated_start_s=percentiles(first_latency),
                gap_reasons=dict(Counter(g["reason"] for g in gaps)),
            )
            totals.update(counts)
    if trace and trace[-1]["label"] == "analysis drained":
        elapsed = trace[-1]["at"] - earliest
        report["timing"] = dict(
            wall_seconds=round(elapsed, 2),
            aggregate_fps=round(totals["frames"] / elapsed, 2),
            video_seconds_per_wall_second=round(totals["seconds"] / elapsed, 3),
            drain_seconds=round(trace[-1]["at"] - trace[-2]["at"], 2),
        )
    report["totals"] = dict(totals)
    report["delay_from_estimated_end_s"] = percentiles(delays)
    report["delay_from_estimated_start_s"] = percentiles(first_delays)
    report["workers_segments"] = dict(workers)
    report["stage_per_segment"] = {key: percentiles(samples) for key, samples in rates.items()}
    return report


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Specify the UUID printed by field-pilot.py")
    home = ROOT / "output/field-pilots" / str(UUID(sys.argv[1]))
    print(json.dumps(verify(home), indent=2))
