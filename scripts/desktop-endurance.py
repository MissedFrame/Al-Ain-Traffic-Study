"""Read-only Windows camera preflight, simulated replay, and sustained recorder monitoring."""
import argparse
from contextlib import nullcontext
import json
from pathlib import Path
import sys
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend/src"))

from dataset_tools.paths import _absolute_path_without_reparse
from traffic_api.desktop_endurance import DAY, ERRORS, pilot, preflight, watch
from traffic_api.field_store import field_home


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for name, help_text in [
        ("preflight", "Check the media tools and peak archive budget without contacting any cameras"),
        ("watch", "Passively monitor already recording cameras. No recordings are started or stopped"),
        ("pilot", "Evaluate a completed Full HD analysis trial with verification and picture parity files"),
    ]:
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument("--home", type=Path, default=field_home(ROOT), required=name == "pilot")
        sub.add_argument("--report", type=Path, help="New JSON file in an existing directory")
        if name != "pilot":
            sub.add_argument("--seconds", type=int, default=DAY, help="Target duration in seconds (default 86400)")
        if name in ("pilot", "watch"):
            sub.add_argument("--max-delay", type=int, default=60, help="Analysis delay budget in seconds")
        if name == "watch":
            sub.add_argument("--interval", type=int, default=5, help="Sample interval from 1 to 30 seconds")
            sub.add_argument("--physical-confirmed", action="store_true",
                             help="Operator confirms every configured feed is a physical field camera")
            sub.add_argument("--require-live", action="store_true", help="Fail the check on delayed analysis")
    args = parser.parse_args()
    try:
        home = _absolute_path_without_reparse(args.home.absolute())
        path = args.report
        if path is None:
            folder = ROOT / "output/desktop-endurance"
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"{uuid4()}.json"
        path = path.absolute()
        _absolute_path_without_reparse(path.parent)
        if path.suffix.lower() != ".json" or path.exists() or path.resolve() != path or ":" in path.name:
            raise ValueError("Choose an unused .json path")
        if path.is_relative_to(home):
            raise ValueError("Reports must be outside the camera home")
        print("Report destination", path, flush=True)
        history = path.with_suffix(".progress.jsonl")
        with (history.open("x", encoding="utf8") if args.action == "watch" else nullcontext()) as journal:
            def progress(entry):
                print(json.dumps(entry, allow_nan=False), file=journal, flush=True)
                print(f"{entry['duration_seconds']:.1f}s, {entry['samples']} snapshots", flush=True)

            if args.action == "preflight":
                data = preflight(home, args.seconds)
                passed = data["preflight_passed"]
            elif args.action == "pilot":
                data = pilot(home, max_delay=args.max_delay)
                passed = data["capture_passed"] and data["analysis_complete"]
            else:
                data = watch(home, seconds=args.seconds, interval=args.interval, max_delay=args.max_delay,
                             physical_confirmed=args.physical_confirmed, progress=progress)
                passed = data["capture_passed"] and data["duration_met"]
                if args.require_live:
                    passed &= data["live_analysis_passed"]
                if args.physical_confirmed and args.seconds >= DAY:
                    passed &= data["qualified_24h_capture"]
        with path.open("x", encoding="utf8") as stream:
            json.dump(data, stream, indent=2, allow_nan=False)
        print(json.dumps({k: v for k, v in data.items() if k not in ("cameras", "preflight")}, indent=2))
        if data.get("interrupted"):
            return 130
        return 0 if passed else 1
    except FileExistsError:
        print("Report or progress file already exists. Choose a fresh output name.", file=sys.stderr)
        return 2
    except (*ERRORS, AttributeError, RecursionError):
        print("Check the camera configuration, duration, local files and unused report path outside the camera folder.",
              file=sys.stderr)
        if args.action == "watch":
            print("Wait until all cameras are recording and have sealed a clip. "
                  "Physical qualification requires confirmed non-loopback sources.", file=sys.stderr)
        if args.action == "pilot":
            print("Use a completed desktop analysis pilot with verified.json and picture-parity.json.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
