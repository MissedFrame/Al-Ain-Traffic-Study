"""Review missed line crossings in time-lapse, overhead or side-on traffic."""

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
    detect = phases.add_parser("detect", help="Observe a line in the original recording")
    review = phases.add_parser("review", help="Compare with the prior recount")
    for command in (detect, review):
        command.add_argument("--result", type=Path, required=True, help="Original counter replay JSON")
        command.add_argument("--output", type=Path, required=True, help="New file for this phase")
    detect.add_argument("--video", type=Path, required=True)
    detect.add_argument("--mode", choices=("aerial", "side"), required=True)
    review.add_argument("--mode", choices=("riders", "aerial", "side"), required=True)
    detect.add_argument("--device", choices=["cpu", "cuda"], default="cpu")
    review.add_argument("--previous", type=Path, required=True, help="Original passage review JSON")
    review.add_argument(
        "--control",
        type=Path,
        required=True,
        help="Verified continuity JSON or fast gate recovery for riders",
    )
    review.add_argument("--trace", type=Path, required=True, help="Original gzipped frame trace")
    review.add_argument("--observations", type=Path, required=True, help="Gzipped output from detect")
    review.add_argument("--wide-observations", type=Path, help="Optional additional --wide pass")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Use a new output file")
    result = load(args.result)
    if result["frames"] <= 0 or result["frames"] != result["session_frames"]:
        parser.error("Supply a single completed recording")
    if args.phase == "detect":
        if args.mode == "aerial":
            if args.device != "cpu":
                parser.error("Overhead detection uses OpenVINO on CPU")
            from study_classification.field_line_views import detect_roofs

            detect_roofs(result, args.video, args.output, ROOT)
            return
        from study_classification.field_gate_detection import detect as observe
        from study_classification.uvh26_detector import create_detector

        observe(
            result,
            args.video,
            args.output,
            create_detector(ROOT, args.device),
            vertical=True,
        )
        return

    from study_classification.field_line_recovery import review as recount

    control = load(args.control)
    previous = load(args.previous)
    for key, path in (("previous_sha256", args.previous), ("input_sha256", args.result)):
        if key in control and control[key] != digest(path):
            parser.error("Prior review used different inputs")
    report = recount(
        result,
        previous,
        control,
        args.trace,
        args.observations,
        args.mode,
        wide_file=args.wide_observations,
    )
    report.update(
        line_control_sha256=digest(args.control),
        line_input_sha256=digest(args.result),
        line_previous_sha256=digest(args.previous),
        line_code_sha256=digest(ROOT / "study_classification/field_line_recovery.py"),
        line_views_sha256=digest(ROOT / "study_classification/field_line_views.py"),
        line_gate_sha256=digest(ROOT / "study_classification/field_gate_recovery.py"),
        line_detection_sha256=digest(ROOT / "study_classification/field_gate_detection.py"),
        line_observations_sha256=digest(args.observations),
        line_wide_sha256=digest(args.wide_observations) if args.wide_observations else None,
    )
    with args.output.open("x", encoding="utf8") as stream:
        json.dump(report, stream, allow_nan=False)
    print(
        "Crossings",
        len(control["events"]),
        "->",
        len(report["events"]),
        report["counts"],
        report["line_counts"],
    )


if __name__ == "__main__":
    main()
