"""Create a separate draft workbook only when automatic speed surveys are commissioned."""

import argparse
import csv
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "backend/src")]

from traffic_api.hsr_speed import COVERAGE, OBSERVATIONS, speed_report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--observations", type=Path, required=True, help="CSV columns " + ",".join(OBSERVATIONS))
    parser.add_argument("--coverage", type=Path, required=True, help="CSV columns " + ",".join(COVERAGE))
    parser.add_argument("--output", type=Path, required=True, help="New .xlsx file")
    args = parser.parse_args()
    try:
        report = speed_report(args.observations, args.coverage, args.output)
    except (ValueError, OSError, csv.Error) as exc:
        parser.error(str(exc))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
