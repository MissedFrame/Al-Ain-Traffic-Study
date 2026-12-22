"""Replay an isolated ten-camera production pilot with scene-specific trials, using its exact MP4s."""
import argparse
from collections import Counter
import json
from pathlib import Path
import runpy
import sys
from uuid import UUID, uuid4

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]
helpers = runpy.run_path(str(Path(__file__).with_name("desktop-classification-check.py")))
PILOTS = helpers["PILOTS"]
PROFILES = {f"cam{i:02}": ("dense_precision" if i in (5, 7) else
            "overhead_precision" if i == 8 else "parallel_precision") for i in range(1, 11)}


def load(home, production):
    verified = json.loads((home / "verified.json").read_bytes())
    pictures = json.loads((home / "picture-parity.json").read_bytes())
    assert verified["pilot"] == home.name and not verified["media_issues"] and not verified["totals"]["gaps"]
    assert PROFILES.keys() == verified["cameras"].keys() == pictures.keys()
    assert len({s["main"]["sha256"] for s in json.loads((home / "sources.json").read_bytes())}) == 10
    rows = {}
    for cid, scene in PROFILES.items():
        info = verified["cameras"][cid]
        assert info["dimensions"] == [1920, 1080] and info["frames"] == info["packets"] == pictures[cid]
        group = [json.loads(line) for line in (home / (cid + "-evidence.ndjson")).read_bytes().splitlines()]
        assert len(group) == info["segments"] and sum(r["result"]["frames"] for r in group) == pictures[cid]
        for item in group:
            profile = item["result"]["profile"]
            assert item["state"] == "done" and item["camera"] == cid
            assert profile["requests"] == 3 and profile["batch_size"] == 1
            assert profile.get("scene_profile") == (None if production else scene)
        rows[cid] = group
    return rows, verified["timing"]


def overhead(old, new):
    from vision.field_overhead import DIGEST
    added = passes = original = 0
    for a, b in zip(old, new, strict=True):
        for key in ("sha", "epoch", "seq", "camera", "line"):
            assert a[key] == b[key]
        assert a.get("started") == b.get("started") and a.get("seconds") == b.get("seconds")
        p, t = a["result"], b["result"]
        assert t["profile"] == {**p["profile"], "scene_profile": "overhead_precision"}
        assert t["detector_sha256"] == DIGEST and t["policy_id"] == "uvh26_field_coverage_v1"
        for key in ("frames", "session_frames", "movement_config", "model_sha256", "software_sha256"):
            assert p[key] == t[key], key
        telemetry = t["telemetry"]
        assert telemetry["overhead_tile_passes"] == 2 * t["frames"]
        passes += telemetry["overhead_tile_passes"]
        original += telemetry["overhead_base_vehicles"]
        added += telemetry["overhead_tile_added"]
    return dict(production=helpers["measure"](old), overhead_precision=helpers["measure"](new),
                detector_changed=True, tile_passes=passes, original_vehicle_boxes=original,
                supplemental_candidates=added)


def total(by_camera):
    sums = Counter()
    classes = Counter()
    crossings = Counter()
    for result in by_camera.values():
        for key in ("frames", "tracks", "crossings", "movements", "extra_views", "worker_seconds",
                    "repeat_flags", "prefetched", "ready_frames"):
            sums[key] += result[key]
        classes.update(result["classes"])
        crossings.update(result["crossing_classes"])
    assert sums["frames"] > 0 and sum(classes.values()) == sums["tracks"] and sum(crossings.values()) == sums["crossings"]
    sums["worker_seconds"] = round(sums["worker_seconds"], 3)
    return dict(**sums, worker_fps=round(sums["frames"] / sums["worker_seconds"], 2),
                classes=dict(classes), crossing_classes=dict(crossings))


def diagnosis(rows):
    """Use the final class/reason for a track in its own session, including repeat crossings."""
    latest = {}
    passages = []
    for entry in rows:
        result = entry["result"]
        session = result["session_id"]
        for obj in result["tracks_detail"]:
            latest[session, obj["track_id"]] = obj
        passages.extend((session, r["track_id"]) for r in result["events"])
    unknown = [k for k in passages if latest[k]["study_class"] == "UNKNOWN"]
    return dict(
        unique_crossing_tracks=len(set(passages)),
        unique_unknown_crossing_tracks=len(set(unknown)),
        unknown_track_reasons=dict(Counter(obj["reason"] for obj in latest.values() if obj["study_class"] == "UNKNOWN")),
        unknown_crossing_reasons=dict(Counter(latest[k]["reason"] for k in unknown)),
        detector_wait_seconds=(round(sum(row["result"]["telemetry"]["detector_wait_ms"] for row in rows) / 1000, 4)
                               if all("detector_wait_ms" in row["result"]["telemetry"] for row in rows) else None),
    )


def compare(before, after):
    assert before.keys() == after.keys() == PROFILES.keys()
    cameras = {}
    for cid, profile in PROFILES.items():
        old, new = before[cid], after[cid]
        if profile == "overhead_precision":
            result = overhead(old, new)
        else:
            result = helpers["compare"](old, new, profile)
        for row in new:
            r = row["result"]
            assert r["telemetry"]["detector_prefetch_frames"] == max(0, r["frames"] - 1)
        result["diagnosis"] = {"production": diagnosis(old), "trial": diagnosis(new)}
        cameras[cid] = result
    groups = {}
    for profile in sorted(set(PROFILES.values())):
        members = [cid for cid, scene in PROFILES.items() if scene == profile]
        production = total({cid: cameras[cid]["production"] for cid in members})
        trial = total({cid: cameras[cid][profile] for cid in members})
        groups[profile] = dict(cameras=members, production=production, trial=trial,
                               speed_change_pct=round(100 * (trial["worker_fps"] / production["worker_fps"] - 1), 2))
    return dict(cameras=cameras, profiles=PROFILES, groups=groups,
                production=total({cid: row["production"] for cid, row in cameras.items()}),
                trial=total({cid: row[PROFILES[cid]] for cid, row in cameras.items()}))


def load_replay(home):
    if (home.resolve() != home or (home / "verified.json").exists() or (home / "sources.json").exists()
            or not (home / "dashboard.json").is_file() or not (home / "pilot-hsr.zip").is_file()):
        raise ValueError("Supply an isolated completed archive replay, not a live pilot.")
    return {cid: [json.loads(line) for line in (home / f"{cid}-evidence.ndjson").read_bytes().splitlines()]
            for cid in PROFILES}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pilot", type=UUID, help="Production ten-camera Windows pilot")
    parser.add_argument("--live", type=UUID, help="Optional separate live trial to report alongside paired results")
    parser.add_argument("--baseline", type=UUID, help="Use a previously completed production replay")
    parser.add_argument("--recheck", type=UUID, help="Recheck an existing completed replay without running inference")
    args = parser.parse_args()
    if not __debug__:
        parser.error("Run with assertions enabled.")
    source = PILOTS / str(args.pilot)
    before, timing = load(source, True)
    if args.recheck and not args.baseline:
        parser.error("Provide --baseline with --recheck to compare two completed replays.")
    ids = [i for i in (args.pilot, args.baseline, args.recheck, args.live) if i is not None]
    if len(ids) != len(set(ids)):
        parser.error("Live pilots and archive replays must all be distinct.")
    if args.live:
        live, live_time = load(PILOTS / str(args.live), False)
    if args.baseline:
        baseline = PILOTS / str(args.baseline)
        paired = load_replay(baseline)
        for cid in PROFILES:
            helpers["compare"](before[cid], paired[cid], None)
    if args.recheck:
        trial = PILOTS / str(args.recheck)
        after = load_replay(trial)
    else:
        trial, after = helpers["replay"](source, list(PROFILES), True, PROFILES)
    # Remove capture, preview and publisher load from both sides of the throughput comparison.
    # Recheck mode must never initiate a new job.
    if not args.baseline:
        baseline, paired = helpers["replay"](source, list(PROFILES), False)
        for cid in PROFILES:
            helpers["compare"](before[cid], paired[cid], None)
    output = compare(paired, after)
    output.update(source=source.name, trial_id=trial.name, production_live=timing,
                  production_replay_id=baseline.name, production_parity=True,
                  production_live_counts=total({cid: helpers["measure"](rows) for cid, rows in before.items()}))
    if args.live:
        output.update(live_id=str(args.live), trial_live=live_time,
                      trial_live_counts=total({cid: helpers["measure"](rows) for cid, rows in live.items()}))
    path = trial / (f"precision-recheck-{uuid4()}.json" if args.recheck else "precision-comparison.json")
    with path.open("x", encoding="utf-8") as f:
        json.dump(output, f, indent=2)
    print(json.dumps({k: v for k, v in output.items() if k not in ("cameras", "groups")}), flush=True)
    print("Paired comparison passed", path, flush=True)


if __name__ == "__main__":
    main()
