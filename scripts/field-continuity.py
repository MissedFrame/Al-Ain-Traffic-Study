"""Recount one completed field replay using its original video and observation trace."""

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    from study_classification.field_continuity import repair
    from study_classification.field_vehicle_views import digest

    parser = argparse.ArgumentParser(description=__doc__)
    for name, help_text in (
        ("result", "Original counter replay JSON with trace hash"),
        ("previous", "Passage review trial JSON from the same replay"),
        ("video", "Original video file"),
        ("trace", "Gzipped frame observations from the counter replay"),
        ("output", "New JSON audit file"),
    ):
        parser.add_argument("--" + name, type=Path, required=True, help=help_text)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Choose a new output path")
    result = json.loads(args.result.read_text(encoding="utf-8-sig"))
    prior = json.loads(args.previous.read_text(encoding="utf-8-sig"))
    result_sha = digest(args.result)
    if prior.get("input_sha256", result_sha) != result_sha:
        parser.error("Prior review belongs to a different replay")
    report = repair(result, prior, args.video, args.trace)
    report.update(
        input_sha256=result_sha,
        previous_sha256=digest(args.previous),
        code_sha256=digest(ROOT / "study_classification/field_continuity.py"),
    )
    with args.output.open("x", encoding="utf8") as f:
        json.dump(report, f, allow_nan=False)
    print(
        "Frames",
        report["frames"],
        "joins",
        len(report["links"]),
        "crossings",
        len(report["events"]),
        report["counts"],
    )


if __name__ == "__main__":
    main()
