"""Download the RT-DETRv2-X benchmark checkpoints into the existing UVH-26 runtime."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import runpy
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from classifier_benchmark.detector_adapters import BMD45_X, UVH26_X  # noqa: E402
from study_classification.uvh26_detector import (  # noqa: E402
    ASSET_DIRECTORY,
    SOURCE_ARCHIVE,
    SOURCE_ARCHIVE_HASH,
    matches_sha256,
)

UVH26_SETUP = runpy.run_path(str(ROOT / "scripts/setup-uvh26.py"))
FACTORIES = {
    "create_uvh26_x": UVH26_X,
    "create_bmd45_x": BMD45_X,
}
RUNTIME_CHECK = (
    "import sys; from pathlib import Path; import numpy as np; "
    "from classifier_benchmark import detector_adapters; "
    "detector = getattr(detector_adapters, sys.argv[1])(Path.cwd(), sys.argv[2]); "
    "results = detector.predict([np.zeros((320, 640, 3), dtype=np.uint8)]); "
    "assert len(results) == 1; print(detector.provenance)"
)


def download(specification) -> None:
    directory = ROOT / specification.directory
    for name, asset in specification.assets.items():
        try:
            UVH26_SETUP["fetch"](asset.url, directory / name, asset.sha256)
        except RuntimeError as error:
            raise RuntimeError(f"{specification.name} download failed SHA-256 verification: {name}") from error


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", choices=("cuda", "cpu"), default="cuda",
                        help="Device for the load check after downloading (default: cuda)")
    parser.add_argument("--skip-load-check", action="store_true",
                        help="Download and verify the files without loading either model")
    arguments = parser.parse_args()
    windows = os.name == "nt"
    runtime = ROOT / ASSET_DIRECTORY
    python = UVH26_SETUP["environment_python"](runtime / ".venv", windows=windows)
    if not python.is_file() or not matches_sha256(runtime / SOURCE_ARCHIVE, SOURCE_ARCHIVE_HASH):
        parser.error("Run scripts/setup-uvh26.py first: these models reuse its runtime and RT-DETRv2 source.")

    for specification in FACTORIES.values():
        download(specification)
    if arguments.skip_load_check:
        print("Benchmark detector files are verified; neither model was loaded.")
        return
    for factory, specification in FACTORIES.items():
        subprocess.run([python, "-c", RUNTIME_CHECK, factory, arguments.device], cwd=ROOT, check=True)
        print(f"{specification.name} loads on {arguments.device.upper()} from {ROOT / specification.directory}.")


if __name__ == "__main__":
    main()
