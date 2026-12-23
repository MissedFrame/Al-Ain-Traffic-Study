"""Set up the isolated UVH-26 classification runtime on a source checkout."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import NamedTemporaryFile
from typing import BinaryIO
from urllib.request import urlopen
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from study_classification.uvh26_detector import (  # noqa: E402
    ASSET_DIRECTORY,
    ASSETS,
    MODEL_ID,
    MODEL_REVISION,
    SOURCE_ARCHIVE,
    SOURCE_ARCHIVE_HASH,
    SOURCE_PACKAGE,
    UPSTREAM_REVISION,
    matches_sha256,
)

WINDOWS_PYTHON = ROOT / ".toolchain/python/cpython-3.12-windows-x86_64-none/python.exe"
WINDOWS_UV = ROOT / ".toolchain/uv/uv.exe"
PYTHON_VERSION = "3.12"
RUNTIME_CHECK = (
    "import sys; from pathlib import Path; import numpy as np; "
    "from study_classification.uvh26_detector import create_detector; "
    "detector = create_detector(Path.cwd(), sys.argv[1]); "
    "results = detector.predict([np.zeros((320, 640, 3), dtype=np.uint8)]); "
    "assert len(results) == 1; print(detector.provenance)"
)
DEPENDENCIES = (
    "av==13.0.0",
    "faster-coco-eval==1.7.2",
    "numpy==1.26.4",
    "pillow==13.0.0",
    "PyYAML==6.0.2",
    "scipy==1.17.1",
    "tensorboard==2.19.0",
)


def install_file(source: BinaryIO, destination: Path, expected_hash: str | None = None) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
        temporary = Path(stream.name)
    try:
        with temporary.open("wb") as stream:
            shutil.copyfileobj(source, stream)
        if expected_hash is not None and not matches_sha256(temporary, expected_hash):
            raise RuntimeError(f"UVH-26 download failed SHA-256 verification: {destination.name}")
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def fetch(url: str, destination: Path, expected_hash: str) -> None:
    if matches_sha256(destination, expected_hash):
        return
    print(f"Downloading {destination.name}", flush=True)
    with urlopen(url, timeout=90) as source:
        install_file(source, destination, expected_hash)


def prepare_source(assets: Path) -> None:
    archive = assets / SOURCE_ARCHIVE
    fetch(
        f"https://codeload.github.com/lyuwenyu/RT-DETR/zip/{UPSTREAM_REVISION}",
        archive,
        SOURCE_ARCHIVE_HASH,
    )
    license_path = SOURCE_PACKAGE.parents[1] / "LICENSE"
    with ZipFile(archive) as zipped:
        destination = assets / "upstream" / license_path
        if not destination.is_file() or destination.read_bytes() != zipped.read(license_path.as_posix()):
            with zipped.open(license_path.as_posix()) as source:
                install_file(source, destination)


def host_toolchain(*, windows: bool) -> tuple[str, str] | None:
    """Return uv and the interpreter it builds the runtime with, when both are available."""
    if windows:
        if WINDOWS_PYTHON.is_file() and WINDOWS_UV.is_file():
            return str(WINDOWS_UV), str(WINDOWS_PYTHON)
        return None
    uv = shutil.which("uv")
    return (uv, PYTHON_VERSION) if uv else None


def environment_python(venv: Path, *, windows: bool) -> Path:
    return venv / ("Scripts/python.exe" if windows else "bin/python")


def verification_command(venv: Path, device: str, *, python: str, windows: bool) -> list:
    if windows:
        return [python, "-I", "-S", ROOT / "scripts/run-python.py", "--venv", venv, "--", "-c", RUNTIME_CHECK, device]
    return [environment_python(venv, windows=False), "-c", RUNTIME_CHECK, device]


def prepare_runtime(assets: Path, device: str, *, uv: str, python: str, windows: bool) -> Path:
    venv = assets / ".venv"
    if not (venv / "pyvenv.cfg").is_file():
        subprocess.run([uv, "venv", "--python", python, venv], check=True)
    pip = [uv, "pip", "install", "--python", environment_python(venv, windows=windows)]
    torch_build = "cu128" if device == "cuda" else "cpu"
    subprocess.run(
        [*pip, f"--index=https://download.pytorch.org/whl/{torch_build}",
         f"torch==2.7.1+{torch_build}", f"torchvision==0.22.1+{torch_build}"],
        check=True,
    )
    subprocess.run([*pip, *DEPENDENCIES], check=True)
    return venv


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", choices=("cuda", "cpu"), default="cuda", help="Torch runtime to install (default: cuda)")
    args = parser.parse_args()
    windows = os.name == "nt"
    toolchain = host_toolchain(windows=windows)
    if toolchain is None:
        parser.error("Set up this source checkout's Python and uv toolchain first."
                     if windows else "Install uv and put it on PATH first.")
    uv, python = toolchain

    assets = ROOT / ASSET_DIRECTORY
    for name, (remote, expected_hash) in ASSETS.items():
        fetch(
            f"https://huggingface.co/{MODEL_ID}/resolve/{MODEL_REVISION}/{remote}?download=true",
            assets / name,
            expected_hash,
        )
    prepare_source(assets)
    venv = prepare_runtime(assets, args.device, uv=uv, python=python, windows=windows)
    subprocess.run(verification_command(venv, args.device, python=python, windows=windows), cwd=ROOT, check=True)
    print(f"UVH-26 {args.device.upper()} runtime is ready at {venv}.")


if __name__ == "__main__":
    main()
