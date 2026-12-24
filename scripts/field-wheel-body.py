"""Offline wheel/body trial. Inputs and original class decisions are read-only."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

def main():
    from study_classification.field_body import BodyScorer
    from study_classification.field_vehicle_views import collect, digest
    from study_classification.field_wheel_body import classify
    from study_classification.field_wheels import WheelScorer
    opts = argparse.ArgumentParser(description=__doc__)
    opts.add_argument("--result", type=Path, required=True, help="Single-recording field result JSON")
    opts.add_argument("--video", type=Path, required=True)
    opts.add_argument("--trace", type=Path, help="Gzip replay trace, otherwise use embedded frame_geometry")
    opts.add_argument("--models", type=Path, required=True, help="Local body/ and truckwheel/ directories")
    opts.add_argument("--body-device", choices=("cpu", "cuda"), default="cpu",
                      help="Use CPU float32 or CUDA float16 for the body model")
    mode = opts.add_mutually_exclusive_group()
    mode.add_argument("--three-wheelers", action="store_true",
                      help="Verify a separate 3W class after recovery using local UVH-26 weights")
    mode.add_argument("--baseline-only", action="store_true",
                      help="Run the fixed-spacing wheel/body trial without short-track recovery")
    opts.add_argument("--output", type=Path, required=True, help="New run directory")
    args = opts.parse_args()
    result = json.loads(args.result.read_text(encoding="utf-8-sig"))
    if result.get("session_frames", result["frames"]) != result["frames"]:
        opts.error("Supply a single continuous recording, not one segment from a multi-segment session.")
    # A field replay contains source_info. A standalone worker result needs a
    # source hash from its corresponding, sealed queue record.
    if not result.get("source_info", {}).get("sha256"):
        opts.error("Missing source_info.sha256 from the recording manifest")
    folder = args.output
    folder.mkdir(parents=True, exist_ok=False)
    views = folder/"views"
    meta = collect(args.video, result, views, archive=args.trace)
    print("Decoded", meta["frames"], "frames. Selected", len(meta["views"]), "views.", flush=True)
    wheel_file, body_file = folder/"wheels.json", folder/"body.json"
    wheel = WheelScorer(args.models/"truckwheel"/"best.pt")
    wheel.run(views, wheel_file)
    body = BodyScorer(args.models/"body", device=args.body_device)
    body.run(views, body_file)
    first_pass = report = classify(result, views, body_file, wheel_file)
    if not args.baseline_only:
        from study_classification.field_recovery import recover
        from study_classification.field_track_links import link_tracks

        with (folder/"previous.json").open("x", encoding="utf8") as f:
            json.dump(report, f, allow_nan=False)
        targets = {t["track"] for t in report["tracks"] if t["trial"] == "UNKNOWN"}
        if targets:
            overhead = result["profile"].get("scene_profile","").startswith("overhead")
            sub = folder/"recovery"
            crops = sub/"views"
            collect(args.video, result, crops, archive=args.trace, recovery_ids=targets)
            link_tracks(result, args.trace, views, crops, sub/"links.json")
            wheel.run(crops, sub/"wheels.json", recovery=True, overhead=overhead)
            body.run(crops, sub/"body.json")
            if overhead:
                from study_classification.field_distant import zoom
                zoom(args.video, crops, sub/"zoom.json")
                del body
                aerial = BodyScorer(args.models/"body", device=args.body_device, aerial=True)
                aerial.run(crops, sub/"aerial.json")
            report = recover(result, report, views, crops, sub/"body.json", sub/"wheels.json",
                             sub/"links.json", sub/"zoom.json", sub/"aerial.json")
    if args.three_wheelers:
        from study_classification.field_three_wheeler import apply_three_wheelers, crossing_views, verify_views
        from study_classification.uvh26_detector import create_detector

        with (folder/"pre-3w.json").open("x", encoding="utf8") as f:
            json.dump(report, f, allow_nan=False)
        if targets and overhead:
            del aerial
            body = BodyScorer(args.models/"body", device=args.body_device)
        line = crossing_views(result, report, args.video, args.trace, body, folder/"line")
        del body
        detector = create_detector(ROOT, args.body_device)
        evidence = verify_views(result, first_pass, report, args.video, args.trace, detector,
                                folder/"three-wheelers.json", line_views=line)
        report = apply_three_wheelers(result, first_pass, report, evidence, line_views=line)
    report["input_sha256"] = digest(args.result)
    lookup = {t["track"]: t for t in report["tracks"]}
    report["events"] = [{**e, "trial":lookup[e["track_id"]]["trial"]} for e in result.get("events", [])]
    with (folder/"trial.json").open("x", encoding="utf8") as f:
        json.dump(report, f, allow_nan=False)
    print("Trial changes", sum(t["trial"] != t["before"] for t in report["tracks"]), "of",
          len(report["tracks"]), "track classifications. Check trial.json before use.")


if __name__ == "__main__":
    main()
