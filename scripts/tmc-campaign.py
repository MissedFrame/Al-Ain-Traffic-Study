"""Local cross-shift TMC review package. Always a draft, even with every site reconciled."""

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "backend/src")]
from traffic_api.tmc_export import movements, package, quarters, table

__all__ = ["movements", "package", "quarters", "table"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--job",
        action="append",
        default=[],
        help="Select one frozen job per recording. Repeat for all shifts.",
    )
    parser.add_argument(
        "--include-media", action="store_true", help="Embed the original video files in this private package."
    )
    args = parser.parse_args()
    result = package(args.home, args.output, args.job, args.include_media)
    print(
        json.dumps(
            {
                k: result[k]
                for k in (
                    "status",
                    "count_status",
                    "certified",
                    "expected_quarters",
                    "covered_quarters",
                    "duplicate_quarters",
                    "source_clips",
                    "included_clips",
                    "source_frames",
                    "included_frames",
                    "field_evidence_gaps",
                    "blockers",
                )
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
