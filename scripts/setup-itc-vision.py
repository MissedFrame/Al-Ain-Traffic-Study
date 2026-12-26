"""Prepare the isolated, local seven-class recognition extension for this source checkout."""
import argparse
from hashlib import file_digest
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from study_classification.itc_vision import ASSETS, AXLE, DIGESTS, ENCODER, REVISIONS


def checked(path, digest):
    with path.open("rb") as f:
        if file_digest(f, "sha256").hexdigest() != digest:
            raise ValueError(f"Model digest mismatch for {path}. No replacement was made.")


def ensure(repo, revision, filename, destination, digest, verify):
    if destination.exists() or verify:
        checked(destination, digest)
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        part = Path(tmp) / "model.part"
        subprocess.run(["curl.exe", "--proto", "=https", "--proto-redir", "=https",
                        "--fail", "--location", "--retry", "2", "--output", str(part),
                        f"https://huggingface.co/{repo}/resolve/{revision}/{filename}"], check=True)
        checked(part, digest)
        part.rename(destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify",action="store_true",help="Verify installed files only, with no downloads")
    args = parser.parse_args()
    specs = runpy.run_path(str(ROOT / "scripts/itc-commercial.py"))
    for name, expected in DIGESTS.items():
        repo = AXLE if name == "axle.pt" else ENCODER
        destination = ASSETS / name if repo == AXLE else ASSETS / "siglip2" / name
        ensure(repo, REVISIONS[repo], "best.pt" if repo == AXLE else name, destination, expected, args.verify)
    for name, expected in specs["DIGESTS"].items():
        ensure(specs["MODEL"], specs["REVISION"], name, ASSETS / "qwen" / name, expected, args.verify)
    packages = ASSETS / "packages"
    if not args.verify and not packages.exists():
        with tempfile.TemporaryDirectory(dir=ASSETS) as tmp:
            target = Path(tmp) / "packages"
            subprocess.run([str(ROOT/".toolchain/uv/uv.exe"), "pip", "install", "--python", sys.executable,
                            "--target", str(target), "transformers==4.57.6", "sentencepiece==0.2.1",
                            "numpy==1.26.4", "huggingface-hub==0.36.2", "safetensors==0.8.0",
                            "tokenizers==0.22.2"], check=True)
            target.rename(packages)
    for item in ("transformers-4.57.6.dist-info", "tokenizers-0.22.2.dist-info",
                 "safetensors-0.8.0.dist-info", "huggingface_hub-0.36.2.dist-info"):
        if not (packages/item).is_dir():
            raise RuntimeError(f"Check the ITC vision environment, missing {item}")
    for env in ("backend", "vision-openvino", ".toolchain/uvh26"):
        if not (ROOT / env / ".venv/pyvenv.cfg").is_file():
            raise RuntimeError("Prepare the workstation environments first")
    print("Pinned SigLIP 2, axle and Qwen3-VL assets verified. Local recognition is ready.")


if __name__ == "__main__":
    main()
