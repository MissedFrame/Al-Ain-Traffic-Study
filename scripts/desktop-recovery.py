"""Create, verify or restore a private offline snapshot of the Windows workstation."""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "backend/src")]

from traffic_api import desktop_recovery as recovery
from traffic_api.desktop import DATA


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("create", "verify", "restore"):
        cmd = commands.add_parser(action)
        if action == "create":
            cmd.add_argument("--data-dir", type=Path, help="Defaults to the active workstation data root")
            cmd.add_argument("--home", type=Path, help="Override the default data/field campaign")
        else:
            cmd.add_argument("--snapshot", type=Path, required=True)
            cmd.add_argument("--expected-sha256", help="Previously saved workstation manifest digest")
        if action != "verify":
            cmd.add_argument("--destination", type=Path, required=True)
    args = vars(parser.parse_args(argv))
    action = args.pop("action")
    if action == "create" and args["data_dir"] is None:
        args["data_dir"] = DATA
        if args["home"] is None and os.environ.get("ALAIN_FIELD_HOME"):
            args["home"] = Path(os.environ["ALAIN_FIELD_HOME"])
    try:
        result = {"create": recovery.create, "verify": recovery.verify, "restore": recovery.restore}[action](**args)
        print(json.dumps(dict(action=action, verified=True, encrypted=False, **result), indent=2))
        return 0
    except (recovery.BackupError, recovery.field.WorkloadBusy) as exc:
        print(f"Workstation backup refused. {exc}", file=sys.stderr)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError,
            RecursionError, sqlite3.Error, subprocess.SubprocessError):
        print("Workstation backup refused. Check local paths, account access, offline locks and evidence integrity.",
              file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
