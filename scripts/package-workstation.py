"""Build the offline Windows workstation. Only explicitly listed product inputs are packaged."""
import argparse
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
import subprocess
from uuid import uuid4
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
PYTHON = ".toolchain/python/cpython-3.12-windows-x86_64-none"
RUNTIME = [
    PYTHON, "backend/.venv", "vision-openvino/.venv", ".toolchain/uvh26",
    ".toolchain/ffmpeg/bin", ".toolchain/ffmpeg/LICENSE", ".toolchain/mediamtx/mediamtx.exe",
    ".toolchain/mediamtx/LICENSE", ".toolchain/studio-uvh26-runtime.json",
    "third_party/OTVision/OTVision", "third_party/OTVision/LICENSE", "third_party/OTVision/config.yml",
    "models/active-model.json", "models/model-manifest.json", "models/weights/yolov8n.onnx",
]
PROGRAM = ["output/desktop/Operator", "output/desktop/Recorder", "output/desktop/ui",
           ".toolchain/uvh26/rtdetr-source.zip",
           "backend/src/traffic_api", "dataset_tools", "study_classification", "study_tools", "vision",
           "LICENSE", "NOTICE.md", "THIRD_PARTY_LICENSES.md",
           *["scripts/" + name for name in (
               "run-python.py", "start-desktop.py", "field-cameras.py", "field-node.py", "setup-field-overhead.py",
               "field-recording-review.py", "field-analyze.py", "field-review-requirements.txt", "setup-field-wheel-body.py",
               "desktop-import-check.py", "desktop_validation.py", "desktop-workspace-check.py",
               "field-reference.py", "field-reference.html", "field-reference.cjs", "field-score.py",
               "desktop-qualify.py", "hsr-survey.py", "hsr-counter-check.py", "hsr-endurance.py",
               "hsr-calibrate.py", "hsr-watch.py",
               "desktop-recovery.py", "field-backup.py", "study_backup.py", "desktop-endurance.py", "workstation-tools.py")]]
SKIP = {"__pycache__", ".git", ".pytest_cache", ".ruff_cache", ".env", ".venv", "node_modules"}


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def files(src, runtime):
    if src.is_file():
        yield src
        return
    if not src.is_dir():
        raise FileNotFoundError(src)
    for root, dirs, names in os.walk(src):
        # Generated console entry points and activation scripts contain the
        # builder's absolute paths. The app dispatches modules via run-python.py.
        if runtime and Path(root).parts[-2:] == (".venv", "Scripts"):
            names = [name for name in names if name.lower() in {"python.exe", "pythonw.exe"}
                     or name.lower().endswith((".dll", ".pyd"))]
        # The optional portable profile is workstation state. Never distribute
        # its browser storage, placement settings or the opt-in marker.
        if Path(root) == ROOT / "output/desktop/Operator":
            dirs[:] = [d for d in dirs if d.casefold() != "userdata"]
            names = [n for n in names if n.casefold() != ".portable"]
        dirs[:] = sorted(d for d in dirs if d not in SKIP or (d == ".venv" and Path(root) == ROOT/".toolchain/uvh26"))
        for name in sorted(names):
            p = Path(root) / name
            if name in SKIP or name in {".lock", "direct_url.json", "rtdetr-source.zip"}:
                continue
            if p.suffix in {".pyc", ".pyo", ".pdb", ".sqlite3", ".key", ".pfx", ".log", ".mp4", ".mov"}:
                continue
            if not runtime and "output" not in p.relative_to(ROOT).parts and p.suffix not in {".py",".json",".yaml",".txt",".csv",".yml"}:
                continue
            if p.is_symlink() or not p.is_file():
                raise ValueError(f"Non-regular input {p}")
            yield p


def pack(output, paths, runtime):
    temp = output.with_suffix("." + uuid4().hex + ".partial")
    with ZipFile(temp, "x", allowZip64=True) as archive:
        for source in paths:
            print("Bundling", source, flush=True)
            for p in files(ROOT / source, runtime):
                rel = p.relative_to(ROOT).as_posix()
                if (runtime and p.parent.parts[-2:] == (".venv", "Scripts")
                        and p.name.lower() in {"python.exe", "pythonw.exe"}):
                    # The standard CPython venv redirectors resolve the installed
                    # pyvenv.cfg. Generated uv redirectors can embed the build PC.
                    archive.write(ROOT / PYTHON / "Lib/venv/scripts/nt" / p.name, rel)
                elif p.name == "pyvenv.cfg":
                    archive.writestr(rel, re.sub(r"(?m)^home = .*", "home = @RUNTIME@", p.read_text()))
                elif p.name.startswith("_editable") and p.suffix == ".pth":
                    destination = ROOT / ("backend/src" if "traffic_api" in p.name else "third_party/OTVision")
                    archive.writestr(rel, os.path.relpath(destination, p.parent) + "\n")
                else:
                    archive.write(p, rel)
        if not runtime:
            archive.writestr(".workstation", "1\n")
    print("Hashed", output.name, temp.stat().st_size, flush=True)
    checksum = digest(temp)
    temp.replace(output)
    output.with_suffix(".sha256").write_text(checksum + "\n")
    return checksum


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", default="1.0.7")
    parser.add_argument("--drive-d", action="store_true", help="Build the D-drive edition with local shortcuts.")
    parser.add_argument("--output", type=Path, default=ROOT / "output/Windows-Setup")
    parser.add_argument("--runtime-only", action="store_true")
    parser.add_argument("--reuse-runtime", action="store_true")
    parser.add_argument("--sign", help="Existing Windows code signing certificate thumbprint")
    parser.add_argument("--timestamp-url")
    args = parser.parse_args()
    if not re.fullmatch(r"\d{1,4}\.\d{1,4}\.\d{1,4}", args.version):
        parser.error("Expected major.minor.patch")
    folder = args.output.resolve()
    if args.drive_d and (folder.drive.upper() != "D:" or ROOT.drive.upper() != "D:"):
        parser.error("Build the D-drive edition from D and place the installer on D.")
    folder.mkdir(parents=True, exist_ok=True)
    runtime = folder / "Runtime.zip"
    if args.reuse_runtime:
        r = digest(runtime)
        if r != runtime.with_suffix(".sha256").read_text().strip():
            raise ValueError("Runtime checksum failed")
    else:
        r = pack(runtime, RUNTIME, True)
    if args.runtime_only:
        return
    docs = ["docs/" + n for n in ("WINDOWS_WORKSTATION.md","DESKTOP_RECOVERY.md","DESKTOP_ENDURANCE.md","DESKTOP_IMPORT.md","FIELD_CAMERAS.md","HSR_SURVEY.md")]
    docs += ["docs/" + n for n in ("DISTRIBUTED_WORKERS.md", "DENSE_RECOVERY.md", "CAMERA_QUALIFICATION.md", "FIELD_WHEEL_BODY.md",
                                 "HSR_SUBMISSION.md", "HSR_COUNTERS.md", "HSR_ACCURACY.md", "HSR_OD.md",
                                 "FIELD_SCORING.md", "DENSE_PRECISION.md", "CONCURRENT_INFERENCE.md", "OVERHEAD_PRECISION.md")]
    program = pack(folder / "Workstation.zip", PROGRAM + docs, False)
    subprocess.run([str(ROOT/".toolchain/dotnet/dotnet.exe"), "publish", str(ROOT/"desktop/Setup"),
                    "-c","Release","-p:RestoreLockedMode=true","-o",str(folder),"-p:Version="+args.version,
                    "-p:DriveD=" + ("true" if args.drive_d else "false"),
                    "-p:RuntimeDigest="+r,"-p:ProgramDigest="+program], check=True)
    exe = folder / "AlAin.Setup.exe"
    if args.sign:
        if not args.timestamp_url or not args.timestamp_url.startswith("https://"):
            parser.error("Specify the approved HTTPS timestamp authority")
        subprocess.run(["signtool","sign","/sha1",args.sign,"/fd","SHA256","/tr",args.timestamp_url,"/td","SHA256",str(exe)],check=True)
        subprocess.run(["signtool","verify","/pa",str(exe)],check=True)
    setup_hash = digest(exe)
    members = [(exe, setup_hash), (runtime, r), (folder / "Workstation.zip", program)]
    receipt = [dict(name=p.name, size=p.stat().st_size, sha256=h) for p, h in members]
    (folder / "Release.json").write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    instructions = (ROOT / "desktop/Setup/ReadMe.txt").read_text(encoding="utf-8")
    if args.drive_d:
        instructions = instructions.replace(r"%LOCALAPPDATA%\AlAinStudy", r"D:\AlAinStudy")
        instructions = instructions.replace("close the operator windows", "close the operator")
        instructions = instructions.replace("3. Run AlAin.Setup.exe", "3. Run Install on D.cmd")
        instructions = instructions.replace(
            "4. On first use, open Accounts and audit as the intended administrator.",
            "4. In D:\\AlAinStudy\\Shortcuts, open Accounts and audit as the intended administrator.")
        instructions += (
            "\nD-DRIVE EDITION\n"
            "Setup uses D:\\AlAinStudy and keeps shortcuts inside that folder.\n"
            "An existing installation on another drive is separate. Its projects and\n"
            "accounts are not migrated. Use one shortcut to open the app, then switch\n"
            "pages using the toolbar, Back and Forward. The optional overhead detector\n"
            "is a separate model. See docs\\FIELD_CAMERAS.md in the active version.\n")
        (folder / "Install on D.cmd").write_text(
            '@echo off\nsetlocal\n'
            'if /I not "%~d0"=="D:" (echo Keep the complete installer folder on drive D. & pause & exit /b 1)\n'
            'set "TEMP=%~dp0Setup-temp"\nset "TMP=%TEMP%"\nset "DOTNET_BUNDLE_EXTRACT_BASE_DIR=%TEMP%\\dotnet"\n'
            'if not exist "%TEMP%\\" mkdir "%TEMP%"\n'
            'if not exist "%TEMP%\\" (echo Cannot create the setup folder on D. & pause & exit /b 1)\n'
            '"%~dp0AlAin.Setup.exe"\nexit /b %errorlevel%\n', encoding="ascii")
    (folder / "Read Me.txt").write_text(
        instructions.replace("@VERSION@", args.version).replace(
            "@SIGNING@", "Signed" if args.sign else "Unsigned internal evaluation build"
        ), encoding="utf-8"
    )
    print(json.dumps(dict(version=args.version, setup=str(exe), signed=bool(args.sign),
                          sha256=setup_hash, runtime=r, program=program), indent=2))


if __name__ == "__main__":
    main()
