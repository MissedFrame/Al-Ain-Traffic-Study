"""Set up the isolated runtime and pinned checkpoints of the crop classifiers on a source checkout."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import NamedTemporaryFile
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from classifier_benchmark.crop_classifiers import CHECKPOINTS  # noqa: E402
from dataset_tools.validation import file_sha256  # noqa: E402
from scripts.studio_recording_pilot import ZERO_SHOT_RUNTIME_MANIFEST  # noqa: E402
from study_classification.zero_shot_scorer import ASSET_DIRECTORY, Checkpoint  # noqa: E402

WINDOWS_PYTHON = ROOT / ".toolchain/python/cpython-3.12-windows-x86_64-none/python.exe"
WINDOWS_UV = ROOT / ".toolchain/uv/uv.exe"
PYTHON_VERSION = "3.12"
TORCH_VERSION = "2.7.1"
# PyAV loads first because the product's recording classifier needs both it and Torch in one process on Windows.
RUNTIME_CHECK = (
    "import av, sys; from pathlib import Path; from PIL import Image; "
    "from classifier_benchmark.crop_classifiers import CHECKPOINTS, create_embedder; "
    "from study_classification.recording_zero_shot import create_scorer; "
    "crop = Image.new('RGB', (96, 64)); "
    "print({name: len(create_embedder(name, device=sys.argv[1]).encode([crop])[0]) for name in CHECKPOINTS}); "
    "print('zero-shot prompts scored:', len(create_scorer(Path.cwd(), sys.argv[1]).encode([crop])[0]))"
)
DEPENDENCIES = (
    "av==13.0.0",
    "certifi==2026.11.20",
    "charset-normalizer==3.5.3",
    "cloudpickle==3.1.3",
    "filelock==4.6.1",
    "fsspec==2026.9.0",
    "hf-xet==1.8.2",
    "huggingface-hub==0.36.2",
    "idna==3.22",
    "jinja2==3.1.6",
    "joblib==1.6.0",
    "markupsafe==3.0.3",
    "mpmath==1.3.0",
    "networkx==3.7",
    "numpy==1.26.4",
    "packaging==26.4",
    "pillow==13.0.0",
    "pyyaml==6.0.5",
    "regex==2026.12.19",
    "requests==2.34.2",
    "safetensors==0.8.0",
    "scikit-learn==1.7.2",
    "scipy==1.17.1",
    "setuptools==78.1.0",
    "sympy==1.14.0",
    "threadpoolctl==3.8.0",
    "tokenizers==0.22.2",
    "tqdm==4.70.2",
    "transformers==4.57.6",
    "typing-extensions==4.16.0",
    "urllib3==2.8.1",
)


def fetch(url: str, destination: Path, expected_hash: str) -> None:
    if destination.is_file() and file_sha256(destination) == expected_hash:
        return
    print(f"Downloading {destination.parent.name}/{destination.name}", flush=True)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
        temporary = Path(stream.name)
    try:
        with urlopen(url, timeout=90) as source, temporary.open("wb") as stream:
            shutil.copyfileobj(source, stream)
        if file_sha256(temporary) != expected_hash:
            raise RuntimeError(f"Download failed SHA-256 verification: {destination.parent.name}/{destination.name}")
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def download_checkpoint(checkpoint: Checkpoint) -> None:
    for name, expected_hash in checkpoint.files.items():
        fetch(
            f"https://huggingface.co/{checkpoint.repository}/resolve/{checkpoint.revision}/{name}?download=true",
            checkpoint.directory(ROOT) / name,
            expected_hash,
        )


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


def prepare_runtime(device: str, *, uv: str, python: str, windows: bool) -> Path:
    venv = ROOT / ASSET_DIRECTORY / ".venv"
    if not (venv / "pyvenv.cfg").is_file():
        subprocess.run([uv, "venv", "--python", python, venv], check=True)
    pip = [uv, "pip", "install", "--python", environment_python(venv, windows=windows)]
    torch_build = "cu128" if device == "cuda" else "cpu"
    subprocess.run(
        [*pip, f"--index=https://download.pytorch.org/whl/{torch_build}", f"torch=={TORCH_VERSION}+{torch_build}"],
        check=True,
    )
    subprocess.run([*pip, *DEPENDENCIES], check=True)
    return venv


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", choices=("cuda", "cpu"), default="cuda", help="Torch runtime to install (default: cuda)")
    arguments = parser.parse_args()
    windows = os.name == "nt"
    toolchain = host_toolchain(windows=windows)
    if toolchain is None:
        parser.error("Set up this source checkout's Python and uv toolchain first."
                     if windows else "Install uv and put it on PATH first.")
    uv, python = toolchain

    for checkpoint in CHECKPOINTS.values():
        download_checkpoint(checkpoint)
    venv = prepare_runtime(arguments.device, uv=uv, python=python, windows=windows)
    subprocess.run(verification_command(venv, arguments.device, python=python, windows=windows), cwd=ROOT, check=True)
    (ROOT / ZERO_SHOT_RUNTIME_MANIFEST).write_text(json.dumps({"schema_version": 1, "device": arguments.device}) + "\n")
    print(f"Crop classifier {arguments.device.upper()} runtime is ready at {venv}.")


if __name__ == "__main__":
    main()
