"""Run the local ITC image models on replay tracks, preserving immutable source records."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import sys
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from study_classification import itc_vision


def signature():
    return sha256(Path(itc_vision.__file__).read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def run(source, device, batch_size):
    output = source / "predictions"
    output.mkdir(exist_ok=True)
    files = sorted((source / "tracks").glob("*.json"))
    if not files:
        raise ValueError("No local tracks found. Run itc-video-tracks.py first.")
    model = None
    for file in files:
        raw = file.read_bytes()
        rows = json.loads(raw)
        if len({r["id"] for r in rows}) != len(rows):
            raise ValueError("Repeated track ID")
        meta = dict(tracks_sha256=sha256(raw).hexdigest(), model_code=signature(),
                    models=itc_vision.REVISIONS, device=device)
        target = output / file.name
        if target.exists():
            cached = json.loads(target.read_bytes())
            if cached["metadata"] != meta:
                raise ValueError(f"Prediction inputs changed for {file.name}. Use a new replay folder.")
            print("Retained", file.name, flush=True)
            continue
        model = model or itc_vision.LocalVision(device)
        result = {r["id"]: [] for r in rows}
        crops = [(r["id"], view) for r in rows for view in r["views"]]
        print("Processing", file.stem, len(rows), "tracks", len(crops), "images", flush=True)
        for start in range(0, len(crops), batch_size):
            batch = crops[start:start+batch_size]
            predictions = model.predict(source, [v for _, v in batch])
            for (key, _), item in zip(batch, predictions, strict=True):
                result[key].append(item)
        if file.read_bytes() != raw:
            raise ValueError("Track evidence changed during inference")
        tmp = target.with_suffix("." + uuid4().hex + ".partial")
        tmp.write_text(json.dumps(dict(metadata=meta, predictions=result), allow_nan=False), encoding="utf-8")
        tmp.rename(target)
        print("Completed", file.name, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--device", choices=["cpu", "cuda"], default="cuda")
    parser.add_argument("--batch", type=int, default=16, choices=range(1, 65), metavar="N")
    args = parser.parse_args()
    run(args.input.resolve(strict=True), args.device, args.batch)


if __name__ == "__main__":
    main()
