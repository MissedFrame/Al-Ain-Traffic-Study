"""Install only the optional EdgeFirst VisDrone 640 model. See docs/FIELD_CAMERAS.md."""
from pathlib import Path
from tempfile import NamedTemporaryFile
import argparse
import sys
from urllib.request import urlopen

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
from vision.field_overhead import URL, verify, weights


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, help="Use an already downloaded ONNX file")
    args = parser.parse_args()
    target = weights(root)
    if target.exists():
        verify(target)
    else:
        target.parent.mkdir(exist_ok=True, parents=True)
        with NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
            path = Path(tmp.name)
        try:
            with (args.source.open("rb") if args.source else urlopen(URL, timeout=60)) as src:
                with path.open("wb") as tmp:
                    tmp.write(src.read(12294362))
            verify(path)
            target.hardlink_to(path)
        finally:
            path.unlink(missing_ok=True)
    print("Verified optional EdgeFirst VisDrone detector (AGPL-3.0):", target)


if __name__ == "__main__":
    main()
