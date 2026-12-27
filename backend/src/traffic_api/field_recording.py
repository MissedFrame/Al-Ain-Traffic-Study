"""Local scheduling and runtime checks for automatic recording analysis."""
import json
import os
from pathlib import Path
import subprocess
import sys

from .field_movements import counting_line
from .python_runtime import environment_python, python_command

ROOT = Path(__file__).resolve().parents[3]
MODES = {
    "standard": "coverage",
    "dense": "dense",
    "riders": "dense",
    "aerial": "overhead_consensus",
    "overhead": "overhead_consensus",
    "side": "coverage",
}


def scene_for(mode, line):
    if not isinstance(mode, str) or mode not in MODES:
        raise ValueError("Unknown recording profile")
    if counting_line(line) is None:
        raise ValueError("A counting line is required for automatic analysis")
    x, y, end, bottom = line
    if mode in ("riders", "aerial", "dense") and not (x < end and 0 < y < 1 and y == bottom):
        raise ValueError("Draw a horizontal counting line from left to right")
    if mode == "side" and not (y < bottom and 0 < x < 1 and x == end):
        raise ValueError("Draw a vertical counting line from top to bottom")
    return MODES[mode]


def ready(*, overhead=False):
    """Cheap availability check. Each loader validates model contents before inference."""
    from study_classification.field_body import FILES
    from vision.field_overhead import weights

    if overhead and not weights(ROOT).is_file():
        return False
    return all((ROOT / path).is_file() for path in (
        ".toolchain/uvh26/.venv/pyvenv.cfg",
        ".toolchain/uvh26/UVH-26-MV-RT-DETRv2-S.pth",
        ".toolchain/uvh26/rtdetr-source.zip",
        "vision-openvino/.venv/pyvenv.cfg",
        ".toolchain/field-review/deps/transformers/__init__.py",
        *(f"output/wheel-models/body/{name}" for name in FILES),
        "output/wheel-models/truckwheel/best.pt",
        "models/weights/candidates/yolov8s.pt",
    ))


def review_batch(jobs):
    """Run under the field engine's GPU reservation or the batch caller's exclusive lock."""
    python = environment_python(ROOT / ".toolchain/uvh26/.venv")
    command = python_command(python, [str(ROOT / "scripts/field-recording-review.py")])
    subprocess.run(
        command, cwd=ROOT, check=True,
        # The OpenVINO parent hides CUDA. Match the existing field UVH child
        # on the reserved local device without changing the parent's mask.
        env=dict(os.environ, CUDA_VISIBLE_DEVICES="0", OMP_NUM_THREADS="3",
                 OPENBLAS_NUM_THREADS="1", YOLO_AUTOINSTALL="false"),
        input=json.dumps(jobs, allow_nan=False).encode("utf8"),
        stdout=sys.stderr,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
