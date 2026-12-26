"""Focused second opinion on commercial body style and visible axle configuration."""
import argparse
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import sys
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from study_classification.itc_vision import ASSETS, read_crop

MODEL = "Qwen/Qwen3-VL-2B-Instruct"
REVISION = "89644892e4d85e24eaac8bacfd4f463576704203"
DIGESTS = {
    "model.safetensors": "7de1838c87a5349b016c26a1c3f7d2bc400a3d485f95ef39a7059ffd734977a0"
}
OPTIONS = {
    "A": "CAR", "B": "MC", "C": "VAN", "D": "BUS", "E": "RIGID2", "F": "RIGID3",
    "G": "ARTIC3PLUS", "H": "TRUCK_UNCLEAR", "I": "OTHER", "J": "UNKNOWN",
}
PROMPT = """Inspect the vehicle in the center. Ignore signs and text. Select the visible body type.
A: Passenger car, sedan, taxi, hatchback or SUV
B: Motorbike or motor scooter
C: Light enclosed panel or delivery van, without passenger side windows
D: Full-size public bus or passenger coach
E: Single rigid goods truck, exactly two visible axle positions
F: Single rigid goods truck, exactly three visible axle positions
G: Articulated tractor pulling a separate semi-trailer with three or more axles in total
H: Goods truck but unclear number of axles or uncertain trailer connection
I: Pickup, minibus, auto rickshaw, bicycle, pedestrian or other vehicle
J: Unclear image or ambiguous subject
Choose H if the truck configuration cannot be seen. Reply with just the letter."""


def select(row, preds):
    """Only uncertain commercial or conflicting vehicles. Independent of reference labels."""
    choices = []
    for view, p in zip(row["views"], preds, strict=True):
        if view["sha256"] != p["sha256"]:
            raise ValueError("Mismatched image")
        if view["boundary"] or view["overlap_fraction"] > .48 or min(view["width_px"], view["height_px"]) < 28:
            continue
        choices.append((view, max(p["scores"], key=p["scores"].get)))
    commercial = {"BUS","RIGID","ARTIC","MINIBUS","VAN","PICKUP"}
    if not any(label in commercial for _, label in choices) and row["label"] not in ("truck","bus"):
        return []
    ordered = sorted((v for v, _ in choices), key=lambda v: -v["quality"])
    selected = []
    for view in ordered:
        if all(abs(view["elapsed_us"]-v["elapsed_us"]) >= 100_000 for v in selected):
            selected.append(view)
        if len(selected) == 3:
            break
    return selected if len(selected) >= 2 else []


class Inspector:
    def __init__(self, device):
        folder = ASSETS / "qwen"
        for name, expected in DIGESTS.items():
            with (folder / name).open("rb") as f:
                if file_digest(f, "sha256").hexdigest() != expected:
                    raise ValueError("Unexpected commercial model asset " + name)
        os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1")
        sys.path.append(str(ASSETS / "packages"))
        import torch
        from transformers import AutoProcessor, Qwen3VLForConditionalGeneration
        self.torch = torch
        self.device = device
        torch.set_num_threads(3)
        self.pre = AutoProcessor.from_pretrained(folder, local_files_only=True)
        self.pre.tokenizer.padding_side = "left"
        self.net = Qwen3VLForConditionalGeneration.from_pretrained(
            folder, dtype=torch.bfloat16 if device == "cuda" else torch.float32, local_files_only=True
        ).to(device).eval()
        self.ids = [self.pre.tokenizer.encode(t, add_special_tokens=False) for t in OPTIONS]
        if any(len(x) != 1 for x in self.ids):
            raise ValueError("Unexpected answer tokenization")
        self.ids = [x[0] for x in self.ids]
        self.prompt = self.pre.apply_chat_template(
            [{"role": "user","content": [{"type":"image"}, {"type":"text","text":PROMPT}]}],
            tokenize=False, add_generation_prompt=True)

    def predict(self, base, views):
        from PIL import Image
        images = []
        for v in views:
            image = read_crop(base, v)
            factor = min(3., 352 / max(image.size))
            images.append(image.resize(tuple(round(a*factor) for a in image.size), Image.Resampling.BICUBIC))
        inputs = self.pre(images=images, text=[self.prompt]*len(images), padding=True, return_tensors="pt")
        with self.torch.inference_mode():
            logits = self.net(**inputs.to(self.device), use_cache=False, logits_to_keep=1).logits[:, -1, :].float()
            overall = logits.softmax(-1)[:, self.ids]
            top = overall.argmax(-1).tolist()
        for view, index, probs in zip(views, top, overall.tolist(), strict=True):
            yield dict(frame=view["frame"], sha256=view["sha256"], choice=list(OPTIONS.values())[index],
                       token_score=round(probs[index], 5), mass=round(sum(probs), 5))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--device", choices=["cuda","cpu"], default="cuda")
    parser.add_argument("--batch", type=int, default=6, choices=range(1, 17), metavar="N")
    args = parser.parse_args()
    base = args.input.resolve(strict=True)
    folder = base / "commercial"
    folder.mkdir(exist_ok=True)
    model = None
    files = sorted((base / "tracks").glob("*.json"))
    if not files:
        parser.error("Missing track inputs")
    for file in files:
        raw = file.read_bytes()
        data = (base / "predictions" / file.name).read_bytes()
        first = json.loads(data)
        if first["metadata"]["tracks_sha256"] != sha256(raw).hexdigest():
            raise ValueError("First pass track digest mismatch")
        meta = dict(model=MODEL, revision=REVISION, device=args.device, input_sha256=sha256(data).hexdigest(),
                    script_sha256=sha256(Path(__file__).read_bytes().replace(b"\r\n", b"\n")).hexdigest())
        target = folder / file.name
        if target.exists():
            if json.loads(target.read_bytes())["metadata"] != meta:
                raise ValueError("Changed inputs or model. Choose a fresh folder.")
            continue
        pairs = [(r["id"], v) for r in json.loads(raw) for v in select(r, first["predictions"][r["id"]])]
        print(file.stem, len(pairs), "commercial views", flush=True)
        result = {}
        for i in range(0, len(pairs), args.batch):
            batch = pairs[i:i+args.batch]
            model = model or Inspector(args.device)
            predictions = model.predict(base, [v for _, v in batch])
            for (key, _), pred in zip(batch, predictions, strict=True):
                result.setdefault(key, []).append(pred)
        temp = target.with_suffix("." + uuid4().hex + ".partial")
        temp.write_text(json.dumps(dict(metadata=meta, predictions=result),allow_nan=False),encoding="utf-8")
        temp.rename(target)


if __name__ == "__main__":
    main()
