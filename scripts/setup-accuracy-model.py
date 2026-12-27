"""Fetch a pinned comparison checkpoint on a host without PowerShell.

Counterpart of scripts/setup-accuracy-model.ps1. The checkpoint is verified
against its model manifest before it is installed. The CPU ONNX export is
optional here because it is not bit-identical between hosts.
"""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend.src.traffic_api.python_runtime import environment_python  # noqa: E402

MODELS = ("yolov8s", "yolov8m", "yolov8m-1280")
CHECKPOINTS = ("yolov8s.pt", "yolov8m.pt")


def file_sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def pinned_checkpoint(model):
    manifest = json.loads((ROOT / f"models/model-manifest-{model}.json").read_text(encoding="utf-8-sig"))
    weights = manifest["weights"]
    target = ROOT / weights["file"]
    source = urlsplit(weights["source_url"])
    if (target.name not in CHECKPOINTS or source.scheme != "https" or source.netloc != "github.com"
            or source.path != f"/ultralytics/assets/releases/download/v8.3.0/{target.name}"
            or source.query or source.fragment):
        raise SystemExit("Unexpected checkpoint source in model manifest")
    target.resolve().relative_to((ROOT / "models/weights").resolve())
    return target, weights["source_url"], weights["sha256"]


def install_checkpoint(target, source_url, expected_sha256):
    if target.is_file() and file_sha256(target) == expected_sha256:
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=target.parent, delete=False) as stream:
        download = Path(stream.name)
    try:
        with urlopen(source_url, timeout=180) as response, download.open("wb") as stream:
            shutil.copyfileobj(response, stream, 512 * 1024)
        if file_sha256(download) != expected_sha256:
            raise SystemExit("Downloaded checkpoint does not match the pinned hash")
        download.replace(target)
    finally:
        download.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", choices=MODELS, default="yolov8m")
    parser.add_argument("--export", action="store_true",
                        help="Also export the CPU ONNX model, recording its digest in a local manifest")
    args = parser.parse_args()
    target, source_url, expected_sha256 = pinned_checkpoint(args.model)
    install_checkpoint(target, source_url, expected_sha256)
    print("Verified checkpoint:", target)
    if args.export:
        local_manifest = ROOT / f"models/weights/candidates/{args.model}-local.json"
        subprocess.run(
            [str(environment_python(ROOT / "vision-openvino/.venv")), str(ROOT / "vision/export_accuracy_model.py"),
             "--model", args.model, "--local-manifest", str(local_manifest)],
            cwd=ROOT, check=True,
        )
    print("Runtime selection and camera intent were not changed.")


if __name__ == "__main__":
    main()
