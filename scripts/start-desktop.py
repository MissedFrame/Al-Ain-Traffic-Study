"""Launch the Windows field application without the developer servers."""
import argparse
import ctypes
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend/src"))


def main():
    from traffic_api.desktop import STATE, session, recorder_args, start_recorder
    from traffic_api.desktop_navigation import OperatorHost
    from traffic_api.field_store import field_home
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, default=field_home(STATE.parent.parent))
    modes = parser.add_mutually_exclusive_group()
    for mode in ("field", "review", "projects", "access"):
        modes.add_argument("--" + mode, action="store_const", dest="workspace", const=mode)
    parser.add_argument("--with-recorder", action="store_true", help="Start or reuse the local field manager, disarmed")
    parser.add_argument("--demo", action="store_true", help="Run ten local sources in a new test folder")
    parser.add_argument("--demo-check", action="store_true", help="Automate the isolated demonstration")
    parser.add_argument("--launcher-check", action="store_true", help="Check the camera wall in an isolated workspace")
    parser.add_argument("--recorder", choices=["start", "status", "check", "stop"],
                        help="Manage the independent recorder without opening the operator")
    args = parser.parse_args()
    if args.launcher_check:
        from uuid import uuid4
        check = ROOT / "output/desktop-launcher" / uuid4().hex
        check.mkdir(parents=True)
        with session(check / "field", state_dir=check / "state") as api:
            return api.launch("--smoke", check / "launch.json", "--timeout", 45, timeout=65)
    if args.demo or args.demo_check:
        if args.recorder or args.workspace or args.with_recorder:
            parser.error("Choose only the simulation or a field action.")
        from desktop_validation import demo
        return demo(automated=args.demo_check)
    home = args.home.absolute()
    if args.recorder or args.with_recorder:
        from traffic_api.desktop_access import DesktopAccess
        access = DesktopAccess(STATE, home)
        command = args.recorder or "start"
        try:
            with access.action("operate", "recorder." + command):
                if command == "start":
                    start_recorder(home)
                    print("Recorder online. Use Field controls to start a recording or arm a schedule.")
                else:
                    subprocess.run(recorder_args(command, home), check=True)
        except PermissionError:
            raise SystemExit("Your Windows account does not have recorder permissions.") from None
        except subprocess.CalledProcessError as exc:
            return exc.returncode
        if args.recorder:
            return 0
    if not args.workspace and not args.with_recorder and not (home / "cameras.json").exists():
        from traffic_api.desktop_tests_library import catalog
        if catalog(STATE / "test-runs")["entries"]:
            args.workspace = "review"
    return OperatorHost(home, STATE, args.workspace or "wall").run()


if __name__ == "__main__":
    try:
        result = main()
    except Exception:
        if sys.stderr:
            raise
        result = 1
    if result and not sys.stderr and "--demo-check" not in sys.argv and "--launcher-check" not in sys.argv:
        message = ("The demo could not start. Check the saved video sources, ports 19555 and 20555, "
                   "and available space. Run the demo task in VS Code for diagnostics." if "--demo" in sys.argv
                   else "The operator could not start or lost its private API. Check WebView2 and run "
                   "Build Windows Workstation in VS Code. The recorder operates independently.")
        if "--with-recorder" in sys.argv:
            message = ("Check the field folder, cameras.json, existing recorder status and free space. "
                       "Use the main Al Ain Traffic Study shortcut to open the wall without starting a recorder.")
        ctypes.windll.user32.MessageBoxW(
            0, message,
            "Al Ain Traffic Study", 0x10,
        )
    raise SystemExit(result)
