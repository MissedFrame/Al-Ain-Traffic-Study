"""Native maintenance actions and a non-mutating staged release check."""
from pathlib import Path
import runpy
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend/src"))

from traffic_api.desktop import BINARY, DATA, RECORDER, STATE


def check():
    from traffic_api import desktop_access, desktop_import, desktop_navigation, desktop_projects, desktop_review
    from traffic_api import desktop_recovery, desktop_endurance, desktop_qualification, field_service
    from traffic_api import desktop_overlay, hsr_assess, hsr_counter, hsr_od, hsr_storage, hsr_submission
    from traffic_api.hsr_schedule import append_clock_check
    from traffic_api import hsr_evidence_form, hsr_itc_reports, hsr_itc_graphics, hsr_speed
    from study_classification.itc import DETAILED_CLASSES
    from traffic_api.hsr_project import template
    from datetime import date
    from PIL import Image
    from openpyxl import Workbook
    plan, _ = template(date(2027, 1, 11))
    if tuple(plan.mapping.video_classes) != DETAILED_CLASSES or len(plan.mapping.tube_classes) != 7:
        raise RuntimeError("Missing detailed HSR survey defaults")
    from vision import field_geometry
    from traffic_api.field_transport import signature
    from traffic_api.python_runtime import python_command
    import subprocess

    for item in (BINARY, RECORDER, ROOT / "output/desktop/ui/index.html", ROOT / "scripts/desktop-qualify.py",
                 ROOT / "scripts/hsr-calibrate.py", ROOT / "scripts/hsr-watch.py", ROOT / "scripts/hsr-survey.py",
                 ROOT / "scripts/hsr-speed.py", ROOT / "docs/ITC_1_0_4.md",
                 ROOT / ".toolchain/mediamtx/mediamtx.exe",
                 ROOT / ".toolchain/ffmpeg/bin/ffmpeg.exe", ROOT / ".toolchain/ffmpeg/bin/ffprobe.exe",
                 ROOT / ".toolchain/uvh26/UVH-26-MV-RT-DETRv2-S.pth", ROOT / "models/weights/yolov8n.onnx"):
        if not item.is_file():
            raise FileNotFoundError(item.name)
    signature(ROOT)
    if (ROOT / ".workstation").exists() and DATA != ROOT.parent.parent / "data":
        raise RuntimeError("The installed release must be under versions/")
    for env, command in [
        ("vision-openvino", "import openvino, av, vision.field_worker as worker; worker.detector_weights(worker.ROOT)"),
        (".toolchain/uvh26", "from pathlib import Path; import torch, vision.live_uvh_child; "
         "from study_classification.uvh26_detector import create_detector; torch.set_num_threads(2); "
         "create_detector(Path.cwd(), 'cuda' if torch.cuda.is_available() else 'cpu')"),
    ]:
        args = python_command(ROOT / env / ".venv/Scripts/python.exe", ["-c", command])
        if not Path(args[0]).resolve().is_relative_to((ROOT / ".toolchain/python").resolve()):
            raise ValueError("Unexpected interpreter binding")
        subprocess.run(args, cwd=ROOT, timeout=300, check=True)
    print("Field runtime check passed")


def main():
    if sys.argv[1:] == ["check"]:
        check()
        return 0
    action, source, target, *extra = sys.argv[1:]
    from traffic_api.desktop_access import DesktopAccess

    if action in ("preflight", "watch", "probe", "assess"):
        command = "desktop-qualify.py" if action in ("probe", "assess") else "desktop-endurance.py"
        options = [action, "--home", source, "--report", target]
        if action == "assess":
            if len(extra) != 2 or not all(Path(item).is_absolute() for item in extra):
                raise ValueError("Select the probe and watch JSON reports")
            options += ["--probe", extra[0], "--watch", extra[1]]
        elif action in ("probe", "watch") and extra == ["--physical-confirmed"]:
            options += extra
        elif extra:
            raise ValueError("Unexpected camera options")
        permission = "operate"
    elif action in ("create", "verify", "restore") and not extra:
        command = "desktop-recovery.py"
        options = [action, "--data-dir" if action == "create" else "--snapshot", source]
        if action != "verify":
            options += ["--destination", target]
        permission = "manage"
    else:
        raise ValueError("Unknown maintenance action")
    access = DesktopAccess(STATE, DATA / "field")
    try:
        suffix = ".physical" if extra == ["--physical-confirmed"] else ""
        with access.action(permission, "maintenance." + action + suffix):
            sys.argv = [command, *options]
            code = runpy.run_path(str(ROOT / "scripts" / command))["main"]()
            if code:
                raise SystemExit(code)
    except PermissionError:
        print("Ask a workstation administrator to check your permissions.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
