"""Offline wheel/body trial. Inputs and original class decisions are read-only."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

def main():
    from study_classification.field_automatic import Models, classify_recording
    from study_classification.field_vehicle_views import digest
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
    models = Models(args.models, device=args.body_device, wheel_device="cpu")
    report = classify_recording(models, result, args.video, args.trace, folder,
                                baseline_only=args.baseline_only, three_wheelers=args.three_wheelers)
    report["input_sha256"] = digest(args.result)
    lookup = {t["track"]: t for t in report["tracks"]}
    report["events"] = [{**e, "trial":lookup[e["track_id"]]["trial"]} for e in result.get("events", [])]
    with (folder/"trial.json").open("x", encoding="utf8") as f:
        json.dump(report, f, allow_nan=False)
    print("Trial changes", sum(t["trial"] != t["before"] for t in report["tracks"]), "of",
          len(report["tracks"]), "track classifications. Check trial.json before use.")


if __name__ == "__main__":
    main()
