"""Re-examine ambiguous line crossings in a completed three-wheeler trial."""

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    from study_classification.field_automatic import Models, review_passages
    from study_classification.field_vehicle_views import digest

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--result", type=Path, required=True)
    parser.add_argument("--previous", type=Path, required=True, help="trial.json from --three-wheelers")
    parser.add_argument("--video", type=Path, required=True)
    parser.add_argument("--trace", type=Path)
    parser.add_argument("--models", type=Path, required=True, help="Local wheel and body model directory")
    parser.add_argument(
        "--checker",
        type=Path,
        default=ROOT / "models/weights/candidates/yolov8s.pt",
        help="Verified YOLOv8n, YOLOv8s or YOLO11x checkpoint for ground views",
    )
    parser.add_argument("--device", choices=["cpu", "cuda"], default="cpu")
    parser.add_argument("--output", type=Path, required=True, help="New private review directory")
    args = parser.parse_args()
    previous = json.loads(args.previous.read_text(encoding="utf-8-sig"))
    result = json.loads(args.result.read_text(encoding="utf-8-sig"))
    if previous.get("input_sha256") != digest(args.result):
        parser.error("The prior trial belongs to a different result file.")
    if result.get("session_frames", result["frames"]) != result["frames"]:
        parser.error("Supply a single continuous recording.")
    folder = args.output
    folder.mkdir(parents=True, exist_ok=False)
    models = Models(args.models, args.device, args.checker)
    report = review_passages(models, result, previous, args.video, args.trace, folder / "views")
    report["previous_sha256"] = digest(args.previous)
    with (folder / "trial.json").open("x", encoding="utf8") as f:
        json.dump(report, f, allow_nan=False)
    print("Crossings after review", report["trial_crossing_counts"])


if __name__ == "__main__":
    main()
