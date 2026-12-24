"""Download the two pinned offline models and verify every file before installation."""
from pathlib import Path
from tempfile import NamedTemporaryFile
import argparse
import shutil
import sys
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from study_classification import field_body, field_wheels
from study_classification.field_vehicle_views import digest


def install(folder, model, revision, hashes):
    folder.mkdir(exist_ok=True, parents=True)
    for name, expected in hashes.items():
        dest = folder/name
        if dest.exists():
            if digest(dest) != expected:
                raise ValueError(f"Unexpected existing file: {dest}")
            continue
        url = f"https://huggingface.co/{model}/resolve/{revision}/{name}?download=true"
        with NamedTemporaryFile(dir=folder, delete=False) as handle:
            tmp = Path(handle.name)
        try:
            with urllib.request.urlopen(url, timeout=180) as source, tmp.open("wb") as out:
                shutil.copyfileobj(source, out, 512*1024)
            if digest(tmp) != expected:
                raise ValueError(f"Model hash mismatch: {name}")
            tmp.rename(dest)
        finally:
            tmp.unlink(missing_ok=True)
    print("Verified", model, revision)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", type=Path, required=True)
    location = parser.parse_args().models
    install(location/"body", field_body.MODEL, field_body.REVISION, field_body.FILES)
    install(location/"truckwheel", field_wheels.MODEL, field_wheels.REVISION, {"best.pt":field_wheels.WEIGHTS})
