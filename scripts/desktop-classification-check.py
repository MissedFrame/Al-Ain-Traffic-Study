"""Paired Windows GPU replay of the original clips or one camera in a completed local pilot."""
import argparse
from collections import Counter
import json
from pathlib import Path
import shutil
import time
from uuid import UUID, uuid4
from zipfile import ZipFile

from desktop_validation import ROOT, digest, isolated_config, load_config, running, smoke
from study_classification.itc import DETAIL_FIELDS
from traffic_api.field_media_archive import iter_segments

PILOTS = ROOT / "output/field-pilots"


def geometry(rows):
    classification = {"study_class", "reason", "supporting_views", *DETAIL_FIELDS}
    return [{k: v for k, v in row.items() if k not in classification}
            for row in rows]


def measure(rows):
    # A track can receive a later decision. Resolve every crossing against
    # the final label in that session, including revisions after a rollover.
    tracks = {}
    detailed = {}
    crossings = []
    frames = elapsed = crops = views = repeats = gates = priority = 0
    for row in rows:
        assert row["state"] == "done"
        out = row["result"]
        frames += out["frames"]
        elapsed += out["telemetry"]["wall_ms"]
        crops += out["telemetry"].get("dense_crop_targets", 0)
        views += out["telemetry"].get("coverage_samples", 0)
        repeats += out["telemetry"].get("precision_repeats", 0)
        gates += out["telemetry"].get("precision_gate_targets", 0)
        priority += out["telemetry"].get("precision_priority_targets", 0)
        sid = out["session_id"]
        for obj in out["tracks_detail"]:
            tracks[sid, obj["track_id"]] = obj["study_class"]
            detailed[sid, obj["track_id"]] = obj.get("itc_auto", "UNKNOWN")
        crossings.extend((sid, event["track_id"]) for event in out["events"])
    labels = Counter(tracks.values())
    events = Counter(tracks[key] for key in crossings)
    return dict(frames=frames, tracks=len(tracks), classes=dict(labels), crossings=len(crossings),
                itc_auto_tracks=dict(Counter(detailed.values())),
                itc_auto_crossings=dict(Counter(detailed[key] for key in crossings)),
                crossing_classes=dict(events), worker_seconds=round(elapsed / 1000, 3),
                worker_fps=round(frames * 1000 / elapsed, 2), extra_views=views, crop_targets=crops,
                repeat_flags=repeats, gate_targets=gates, priority_targets=priority,
                movements=sum(len(r["result"].get("movements", ())) for r in rows),
                prefetched=sum(r["result"]["telemetry"].get("detector_prefetch_frames", 0) for r in rows),
                ready_frames=sum(r["result"]["telemetry"].get("detector_ready_frames", 0) for r in rows))


def compare(production, trial, profile="dense_recovery"):
    sessions = {}
    recovered = {}
    known = {}
    for a, b in zip(production, trial, strict=True):
        for key in ("sha", "epoch", "seq", "camera", "line"):
            assert a[key] == b[key], (key, a["seq"])
        p, t = a["result"], b["result"]
        expected = {**p["profile"], "scene_profile": profile} if profile else p["profile"]
        assert a.get("started") == b.get("started") and a.get("seconds") == b.get("seconds")
        assert t["profile"] == expected
        assert "scene_profile" not in p["profile"]
        if profile in (None, "parallel_precision"):
            assert t["policy_id"] == p["policy_id"] and t["policy_sha256"] == p["policy_sha256"]
            assert not t["telemetry"].get("coverage_samples")
        else:
            assert t["policy_id"] == f"uvh26_{profile}_v1"
        for key in ("frames", "session_frames", "tracks", "crossings", "detector_sha256", "model_sha256",
                    "movement_quality", "movement_config", "software_sha256"):
            assert p[key] == t[key], (key, a["seq"])
        assert t["uvh_samples"] == p["uvh_samples"] + t["telemetry"].get("coverage_samples", 0)
        sid = p["session_id"]
        assert sessions.setdefault(sid, t["session_id"]) == t["session_id"]
        for key in ("tracks_detail", "events", "gate_events", "movements"):
            assert geometry(p[key]) == geometry(t[key]), (key, a["seq"])
            if profile in (None, "parallel_precision"):
                assert p[key] == t[key], (key, a["seq"])
            for old, new in zip(p[key], t[key], strict=True):
                if old["study_class"] != "UNKNOWN":
                    assert old["study_class"] == new["study_class"], (key, a["seq"], old["track_id"])
                if key == "tracks_detail":
                    ident = (sid, new["track_id"])
                    known[ident] = old["study_class"]
                    if old["study_class"] != new["study_class"]:
                        assert new["reason"] == "corroborated_field_views"
                        recovered[ident] = new["study_class"]
                    else:
                        recovered.pop(ident, None)
    assert len(sessions) == len(set(sessions.values())) and sessions
    before, after = measure(production), measure(trial)
    assert before["tracks"] == after["tracks"] == len(known)
    return dict(production=before, **{profile or "production_replay": after},
                recovered=[dict(session_id=sid, track_id=tid, study_class=v)
                           for (sid, tid), v in recovered.items()],
                tracking_identical=True, known_classes_preserved=True)


def replay(source, selected, dense, profile="dense_recovery"):
    cfg = load_config(source)
    assert isolated_config(cfg) and source.resolve() == source
    settings = cfg.model_dump()
    settings.update(local_worker=True, workers=[])
    settings["cameras"] = [c for c in settings["cameras"] if c["camera_id"] in selected]
    assert {c["camera_id"] for c in settings["cameras"]} == set(selected)
    plan = json.loads((source / "hsr.json").read_bytes())
    plan["sites"] = [s for s in plan["sites"] if s.get("camera_id") in selected]
    home = PILOTS / str(uuid4())
    assert home.resolve() == home
    home.mkdir(parents=True)
    print(profile if dense else "Production", home, flush=True)
    hashes = {}
    for spec in settings["cameras"]:
        cid = spec["camera_id"]
        spec["scene_profile"] = (profile[cid] if isinstance(profile, dict) else profile) if dense else None
        src, dest = (d / "recordings" / cid for d in (source, home))
        if src.resolve() != src or any(f.resolve() != f for f in src.rglob("*")):
            raise ValueError("Use a closed local archive without links")
        shutil.copytree(src, dest)
        hashes[cid] = []
        for segment in iter_segments(dest):
            media = Path(segment["path"])
            assert media.resolve() == media and media.is_relative_to(dest)
            assert digest(media) == segment["sha256"]
            hashes[cid].append(segment["sha256"])
        assert hashes[cid]
    (home / "cameras.json").write_text(json.dumps(settings), encoding="utf-8")
    (home / "hsr.json").write_text(json.dumps(plan), encoding="utf-8")
    results = {}
    with running(home) as (client, desk):
        start = time.monotonic()
        client.post("/api/field/control", json={"camera_id": "all", "action": "analyze"}).raise_for_status()
        smoke(desk, home, len(selected), focus=False)
        while time.monotonic() - start < 1800:
            status = client.get("/api/field").raise_for_status().json()
            rows = status["cameras"]
            if any(r["analysis"]["failed"] for r in rows):
                raise RuntimeError("Analysis failed")
            if len(rows) == len(selected) and all(
                r["segments"] == len(hashes[r["camera_id"]]) and r["analysis"]["frames"]
                and not r["analysis"]["pending"] and r["analysis"]["enabled"] for r in rows
            ):
                break
            time.sleep(.5)
        else:
            raise TimeoutError("Paired replay timed out")
        print("Analysis including startup", round(time.monotonic() - start, 2), "s", flush=True)
        (home / "dashboard.json").write_text(json.dumps(status, indent=2), encoding="utf-8")
        for cid in selected:
            blob = client.get(f"/api/field/{cid}/export").raise_for_status().content
            (home / (cid + "-evidence.ndjson")).write_bytes(blob)
            rows = [json.loads(line) for line in blob.splitlines()]
            assert [r["sha"] for r in rows] == hashes[cid]
            results[cid] = rows
            print(cid, measure(rows), flush=True)
        archive = home / "pilot-hsr.zip"
        archive.write_bytes(client.get("/api/field/hsr/package?media=true").raise_for_status().content)
        with ZipFile(archive) as z:
            assert z.testzip() is None
            assert json.loads(z.read("manifest.json"))["raw_video_files"] == sum(map(len, hashes.values()))
    return home, results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pilot", type=UUID, help="Completed ten-camera desktop pilot UUID")
    parser.add_argument("--camera", default="cam05")
    parser.add_argument("--profile", choices=("dense_recovery", "hsr_precision", "dense_precision", "parallel_precision"), default="dense_recovery")
    args = parser.parse_args()
    if not __debug__:
        raise RuntimeError("Checks require Python assertions")
    if args.pilot:
        source, selected = PILOTS / str(args.pilot), [args.camera]
        assert (source / "verified.json").is_file() and (source / "picture-parity.json").is_file()
    else:
        source, selected = ROOT / "output/hsr-mixed-upgrade/originals", ["cam01", "cam02"]
        for cid, seconds in zip(selected, [90, 180], strict=True):
            media, = (source / "recordings" / cid).glob("*/segment-*.mp4")
            assert digest(media) == digest(ROOT / f"output/vision/road-traffic-demo/road-traffic-demo-first-{seconds}-seconds.mp4")
    baseline, before = replay(source, selected, False)
    trial, after = replay(source, selected, True, args.profile)
    output = dict(production=baseline.name, **{args.profile: trial.name}, source=source.name,
                  cameras={cid: compare(before[cid], after[cid], args.profile) for cid in selected})
    path = trial / "classification-comparison.json"
    path.write_text(json.dumps(output, indent=2), encoding="utf-8")
    print("Comparison passed", path, flush=True)


if __name__ == "__main__":
    main()
