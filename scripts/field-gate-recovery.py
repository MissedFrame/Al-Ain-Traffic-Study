"""Detect or review previously missed vehicles near a horizontal counting line."""

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def load(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def main():
    from study_classification.field_vehicle_views import digest

    parser = argparse.ArgumentParser(description=__doc__)
    phases = parser.add_subparsers(dest="phase", required=True)
    detect = phases.add_parser("detect", help="Observe the original recording using UVH-26")
    review = phases.add_parser("review", help="Compare with the continuity recount")
    for command in (detect, review):
        command.add_argument("--result", type=Path, required=True, help="Original counter replay JSON")
        command.add_argument("--output", type=Path, required=True, help="New file for this phase")
    detect.add_argument("--video", type=Path, required=True)
    detect.add_argument("--stride", type=int, default=1, help="Sample every Nth source frame")
    detect.add_argument("--batch-size", type=int, default=8)
    detect.add_argument("--wide", action="store_true", help="Use more lateral context for fast vehicles")
    detect.add_argument("--device", choices=["cpu", "cuda"], default="cpu")
    review.add_argument("--previous", type=Path, required=True, help="Original passage review JSON")
    review.add_argument("--control", type=Path, required=True, help="Verified continuity JSON")
    review.add_argument("--trace", type=Path, required=True, help="Original gzipped frame trace")
    review.add_argument("--observations", type=Path, required=True, help="Gzipped output from detect")
    review.add_argument("--wide-observations", type=Path, help="Optional additional --wide pass")
    review.add_argument(
        "--time-lapse", action="store_true", help="High displacement between consecutive frames"
    )
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Use a new output file")
    result = load(args.result)
    if result["frames"] <= 0 or result["frames"] != result["session_frames"]:
        parser.error("Supply a single completed recording")
    if args.phase == "detect":
        from study_classification.field_gate_detection import detect as observe
        from study_classification.uvh26_detector import create_detector

        observe(
            result,
            args.video,
            args.output,
            create_detector(ROOT, args.device),
            stride=args.stride,
            batch_size=args.batch_size,
            wide=args.wide,
        )
        return

    from study_classification.field_gate_recovery import review as recount

    control = load(args.control)
    previous = load(args.previous)
    if (
        control["previous_sha256"] != digest(args.previous)
        or control["input_sha256"] != digest(args.result)
        or control["code_sha256"] != digest(ROOT / "study_classification/field_continuity.py")
    ):
        parser.error("Continuity inputs or code changed, rerun the continuity pass")
    report = recount(
        result,
        previous,
        control,
        args.trace,
        args.observations,
        fast=args.time_lapse,
        wide_file=args.wide_observations,
    )
    report.update(
        control_sha256=digest(args.control),
        code_sha256=digest(ROOT / "study_classification/field_gate_recovery.py"),
        observations_sha256=digest(args.observations),
        wide_sha256=digest(args.wide_observations) if args.wide_observations else None,
    )
    with args.output.open("x", encoding="utf8") as stream:
        json.dump(report, stream, allow_nan=False)
    print(
        "Crossings",
        len(control["events"]),
        "->",
        len(report["events"]),
        report["counts"],
        report["gate_counts"],
    )


if __name__ == "__main__":
    main()
