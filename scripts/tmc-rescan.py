"""Compare a saved TMC draft against a separate 1280 px local video analysis.

Review aid only. Never combine detection IDs, write a camera database, or
attribute ITC classes from a generic detector label. The second detector
operates in a private subprocess and cannot change the running recorder.
"""

import argparse
from collections import Counter
import csv
import gzip
import json
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend/src"))
from traffic_api import desktop_review, tmc_engine, tmc_jobs, tmc_validation
from traffic_api.passage_engine import VEHICLE_LABELS
from traffic_api.tmc_source import Clock, Source, check, digest, encode, stamp

PROFILE = "tmc_precision_v1"
MODEL = "22bbffbdd7df8dbb4a85c766c2b1a930d94bfe93d244786e688923d9d2976ed6"


def manifest(source):
    result = []
    for sid, clips in source.by_session.items():
        parts = []
        for clip in clips:
            media, frames = desktop_review._verified(
                source.home, source.camera, source.shift, clip["epoch"], clip["seq"], clip["sha"]
            )
            check(frames == clip["frames"], "Frame count changed.")
            parts.append(dict(path=str(media), sha=clip["sha"], frames=frames, start_us=clip["start_us"]))
        result.append(dict(session=sid, clips=parts))
    return result


def _stream(source, clock, lines):
    # Use the original verified microsecond clock, including at part boundaries.
    for clip in source.by_session[clock.sid]:
        pts, frames = source.part(clip)
        clock.add(clip, pts)
        for frame, us, _ in frames:
            line = next(lines, "")
            check(line, "Incomplete second pass.")
            sid, fid, observed_us, detections = json.loads(line)
            index = fid - clip["offset_frames"] - 1
            check(sid == clock.sid and fid == frame, "Second pass changed frame order.")
            check(
                abs(observed_us - (clip["start_us"] + pts[index] - pts[0])) <= 1
                and abs(observed_us - us) <= 2001,
                "Second pass changed frame times.",
            )
            for tid, label, confirmed, box in detections:
                if label in VEHICLE_LABELS:
                    yield fid, us, tid, box, confirmed


def alternative(source, doc, trace):
    """Read only the trace generated in this run. Never match by numerical tracker ID."""
    plan = tmc_engine.validate_plan(doc["plan"])
    ctx = doc["context"]
    check(source.source_id == ctx["source_id"] and source.clips == ctx["clips"], "Recording changed.")
    key = digest([PROFILE, MODEL, tmc_jobs.POLICY, source.source_id, plan, doc["sensitivity"]])
    events, quality = [], Counter()
    with gzip.open(trace, "rt", encoding="utf-8") as lines:
        check(json.loads(next(lines)) == dict(profile=PROFILE, model=MODEL), "Different detector profile.")
        for sid in source.by_session:
            clock = Clock(sid)
            result = tmc_engine.recount(plan, _stream(source, clock, lines), sensitivity=doc["sensitivity"])
            quality.update(result["quality"])
            for event in result["events"]:
                event.update(
                    session_id=sid,
                    id=digest([key, sid, event["track_id"], event["ordinal"]]),
                    vehicle_class="UNKNOWN",
                    decision="pending",
                )
                for side in ("entry", "exit"):
                    event[side + "_time"] = stamp(ctx["session_starts"][sid], event[side + "_us"])
                    event[side + "_clip"] = clock.anchor(event[side + "_frame"])
                    event[side + "_before_clip"] = clock.anchor(event[side + "_before"])
                events.append(event)
        check(not lines.read(1), "Unexpected frames after end of recording.")
    context = source.context(key, plan)
    context.update(policy=tmc_jobs.POLICY, clips=source.clips, profile=PROFILE, model=MODEL)
    return dict(context=context, plan=plan, events=events, quality=dict(quality), diagnostic_only=True)


def compare(doc, candidate, tolerance_ms=250):
    check(
        doc["context"]["source_id"] == candidate["context"]["source_id"] and doc["plan"] == candidate["plan"],
        "Use the same source and directed gates.",
    )
    ref = [
        e
        for e in doc["events"]
        if e["decision"] == "accept" or (e["decision"] == "pending" and e["kind"] == "movement")
    ]
    alt = [e for e in candidate["events"] if e["kind"] == "movement"]
    matches, left, right, other, ambiguous = tmc_validation._pairs(ref, alt, tolerance_ms * 1000)
    rows = []

    def put(status, i=None, j=None):
        row = dict(status=status)
        for column, event in [
            ("saved", ref[i] if i is not None else {}),
            ("second", alt[j] if j is not None else {}),
        ]:
            for field in (
                "session_id",
                "id",
                "route_id",
                "track_id",
                "entry_us",
                "exit_us",
                "entry_frame",
                "exit_frame",
                "unstable",
            ):
                row[column + "_" + field] = event.get(field)
        rows.append(row)

    for i, j in other:
        put("different_route", i, j)
    for j in sorted(right - {j for _, j in other}):
        put("second_only", j=j)
    for i in sorted(left - {i for i, _ in other}):
        put("saved_only", i=i)
    for i, j in matches:
        put("same_route_and_times", i, j)
    return dict(
        saved_job=doc["job_id"],
        revision=doc["revision"],
        source_id=doc["context"]["source_id"],
        profile=PROFILE,
        model=MODEL,
        policy=tmc_jobs.POLICY,
        saved=len(ref),
        second=len(alt),
        matched=len(matches),
        ambiguous_matches=ambiguous,
        saved_only=len(left) - len(other),
        second_only=len(right) - len(other),
        different_route=len(other),
        tolerance_ms=tolerance_ms,
        diagnostic_only=True,
    ), rows


def _local_player(destination, doc, candidate, recording):
    """Link only to previously verified local clips. No absolute paths in the CSV."""
    paths = {}
    for session in recording:
        for part in session["clips"]:
            media = Path(part["path"]).resolve(strict=True)
            check(media.as_uri().startswith("file:///"), "Only local video previews are supported.")
            paths[part["sha"]] = media.as_uri()

    def side(event):
        if not event:
            return None
        item = {key: event.get(key) for key in ("track_id", "route_id", "session_id", "unstable", "path")}
        for key in ("entry", "exit"):
            clip = event.get(key + "_clip")
            if clip and clip["sha"] in paths:
                item[key] = [
                    paths[clip["sha"]],
                    clip["seek"],
                    clip["index"] + 1,
                    clip["seq"] + 1,
                    event[key + "_us"],
                ]
        return item

    refs = {e["id"]: e for e in doc["events"]}
    second = {e["id"]: e for e in candidate["events"]}
    metrics, rows = compare(doc, candidate)
    items = [[r["status"], side(refs.get(r["saved_id"])), side(second.get(r["second_id"]))] for r in rows]
    data = encode(dict(metrics=metrics, plan=doc["plan"], items=items)).replace("<", r"\u003c")
    html = Path(__file__).with_name("tmc-comparison.html").read_text(encoding="utf-8")
    with (destination / "review.html").open("x", encoding="utf-8") as stream:
        stream.write(html.replace("/*DATA*/null", data))


def write(destination, doc, candidate, recording=None):
    metrics, rows = compare(doc, candidate)
    destination.mkdir(parents=True, exist_ok=False)
    (destination / "review.json").write_text(encode(candidate), encoding="utf-8")
    with (destination / "comparison.csv").open("x", newline="", encoding="utf-8-sig") as stream:
        if rows:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            for row in rows:
                writer.writerow(
                    {
                        k: (
                            "'" + v
                            if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@"))
                            else v
                        )
                        for k, v in row.items()
                    }
                )
    if recording is not None:
        _local_player(destination, doc, candidate, recording)
    (destination / "summary.json").write_text(json.dumps(metrics, indent=2), encoding="utf-8")
    return metrics


def run(home, camera, shift, job, output):
    home = home.resolve(strict=True)
    output = output.resolve()
    check(
        not output.is_relative_to(home) and not output.exists(), "Choose a new folder outside the recording."
    )
    payload = tmc_jobs.download(home, camera, shift, job, True)
    doc = json.loads(payload)
    source = Source(home, camera, shift, doc["context"]["source_id"])
    with tempfile.TemporaryDirectory(prefix="tmc-") as temp:
        request = Path(temp, "clips.json")
        trace = Path(temp, "observations.gz")
        recording = manifest(source)
        request.write_text(encode(recording), encoding="utf-8")
        subprocess.run(
            [
                sys.executable,
                "-B",
                "-I",
                "-S",
                ROOT / "scripts/run-python.py",
                "--venv",
                ROOT / "vision-gpu/.venv",
                "--",
                ROOT / "scripts/tmc-rescan-worker.py",
                request,
                trace,
            ],
            check=True,
            cwd=ROOT,
        )
        candidate = alternative(source, doc, trace)
    source.recheck(media=True)
    check(
        doc["revision"] == tmc_jobs.detail(home, camera, shift, job)["revision"],
        "Draft changed. Rerun comparison.",
    )
    return write(output, doc, candidate, recording)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--home", required=True, type=Path)
    cli.add_argument("--camera", required=True)
    cli.add_argument("--shift", required=True)
    cli.add_argument("--job", required=True)
    cli.add_argument("--output", required=True, type=Path)
    print(json.dumps(run(**vars(cli.parse_args())), indent=2))
