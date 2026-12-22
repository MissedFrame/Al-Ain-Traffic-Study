"""Check dual RTSP streams and assess an existing camera watch. Never start or stop recording."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend/src"))

from dataset_tools.paths import _absolute_path_without_reparse
from traffic_api import desktop_qualification as qualification
from traffic_api.desktop_endurance import DAY, ERRORS
from traffic_api.field_store import load_config


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    probe = commands.add_parser("probe", help="Decode configured RTSP streams over TCP. Loopback by default")
    probe.add_argument("--sample", type=int, default=3, help="Seconds of video per stream, 1 to 30")
    probe.add_argument("--parallel", type=int, default=2, help="Concurrent camera pairs, 1 to 10")
    probe.add_argument("--seconds", type=int, default=DAY, help="Planned watch duration in seconds")
    probe.add_argument("--physical-confirmed", action="store_true",
                       help="Confirm every configured source is an authorized physical camera on the private LAN")
    assess = commands.add_parser("assess", help="Assess a completed probe and endurance watch offline")
    assess.add_argument("--probe", required=True, type=Path)
    assess.add_argument("--watch", required=True, type=Path)
    assess.add_argument("--require-live", action="store_true", help="Require live analysis within the watch budget")
    for command in (probe, assess):
        command.add_argument("--home", required=True, type=Path, help="Campaign containing cameras.json")
        command.add_argument("--report", required=True, type=Path, help="Unused JSON path outside campaign and archive")
    args = parser.parse_args()
    try:
        if any(isinstance(value, Path) and value.drive.startswith("\\\\") for value in vars(args).values()):
            raise ValueError("Use local paths")
        home = _absolute_path_without_reparse(args.home.absolute())
        archive = load_config(home).archive_root(home)
        path = args.report.absolute()
        _absolute_path_without_reparse(path.parent)
        if (path.suffix.lower() != ".json" or path.exists() or path.resolve() != path or ":" in path.name
                or path.is_relative_to(home) or path.is_relative_to(archive)):
            raise ValueError("Invalid report path")
        if args.action == "probe":
            data = qualification.probe(home, sample=args.sample, parallel=args.parallel, seconds=args.seconds,
                                       physical_confirmed=args.physical_confirmed)
            passed = data["ready_for_watch"] if args.physical_confirmed else data["streams_passed"]
        else:
            data = qualification.assess(home, args.probe.absolute(), args.watch.absolute())
            passed = data["capture_passed"] and (not args.require_live or data["live_analysis_passed"])
        with path.open("x", encoding="utf8") as stream:
            json.dump(data, stream, indent=2, allow_nan=False)
        print(json.dumps({k: v for k, v in data.items() if k not in ("cameras", "preflight")}, indent=2))
        for cid, row in data["cameras"].items():
            issues = row["stream_issues"] + row["site_issues"] + row.get("watch_issues", [])
            if issues:
                print(cid, ", ".join(issues))
        for issue in data.get("preflight", {}).get("issues", []):
            print(issue)
        return 0 if passed else 1
    except KeyboardInterrupt:
        return 130
    except (*ERRORS, AttributeError, RecursionError, RuntimeError):
        print("Check campaign, duration, evidence and unused report path outside the campaign and archive.",
              file=sys.stderr)
        if args.action == "probe":
            print("Use loopback only, or confirm all physical sources with --physical-confirmed. "
                  "Mixed deployments are refused.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
