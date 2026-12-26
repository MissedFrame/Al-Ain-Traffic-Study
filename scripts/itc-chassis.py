"""Ask separate visual questions about tractor articulation and visible wheel positions.

Every answer is advisory. Physical vehicle measurements are never inferred from token scores.
"""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import runpy
from uuid import uuid4

base_module = runpy.run_path(str(Path(__file__).with_name("itc-commercial.py")))
Inspector = base_module["Inspector"]
QUESTIONS = {
    "construction": ("""Which description best fits the goods vehicle at the center?
A. Semi truck. A tractor cab towing a long separate trailer. A distinct joint or gap separates the trailer and tractor.
B. Single rigid truck. Cab and load body share one continuous chassis.
C. A van, a pickup, a bus or a different vehicle.
D. Not enough of the vehicle is visible to tell.
Ignore road and background vehicles. Answer one letter.""",
                     ("ARTIC", "RIGID", "OTHER", "UNKNOWN")),
    "positions": ("""Count the axles of the centered truck, including any trailer. Count wheel hubs on the NEAR SIDE ONLY.
Each wheel position on one side indicates one axle. Do not add wheels on the far side.
Reply with one digit for the number of axles, or 0 if unclear. The number of axles is""", ("TWO", "THREE", "MORE", "MORE", "MORE", "UNKNOWN")),
}


def candidates(predictions, primary):
    for key, choices in predictions.items():
        if not any(p["choice"] in ("RIGID2", "RIGID3", "ARTIC3PLUS", "TRUCK_UNCLEAR") for p in choices):
            if not any(max(p["scores"], key=p["scores"].get) in ("RIGID", "ARTIC") for p in primary[key]):
                continue
        yield key, {p["frame"] for p in choices}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--device", choices=["cuda", "cpu"], default="cuda")
    parser.add_argument("--batch", type=int, default=6, choices=range(1,17), metavar="N")
    args = parser.parse_args()
    model = None
    base = args.input.resolve(strict=True)
    folder = base / "chassis-views"
    folder.mkdir(exist_ok=True)
    files = sorted((base / "tracks").glob("*.json"))
    if not files:
        parser.error("No track records to inspect")
    for file in files:
        raw = (base / "commercial" / file.name).read_bytes()
        meta = dict(input_sha256=sha256(raw).hexdigest(), device=args.device,
                    script_sha256=sha256(Path(__file__).read_bytes().replace(b"\r\n", b"\n")).hexdigest())
        target = folder / file.name
        if target.exists():
            if json.loads(target.read_bytes())["metadata"] != meta:
                raise ValueError("Changed inputs or inspection script. Use a new output folder.")
            continue
        primary = json.loads((base / "predictions" / file.name).read_bytes())["predictions"]
        wanted = dict(candidates(json.loads(raw)["predictions"], primary))
        pairs = [(r["id"], v) for r in json.loads(file.read_bytes()) for v in r["views"]
                 if v["frame"] in wanted.get(r["id"], ()) and v["width_px"] >= 82 and v["height_px"] >= 42]
        answers = {}
        if pairs:
            print(file.stem, len(pairs), "chassis views",flush=True)
            if model is None:
                model = Inspector(args.device)
                letters = model.ids[:4]
            for question, (prompt, labels) in QUESTIONS.items():
                model.ids = letters if question == "construction" else [
                    model.pre.tokenizer.encode(x, add_special_tokens=False)[0] for x in "234560"]
                model.prompt = model.pre.apply_chat_template(
                    [{"role":"user","content":[{"type":"image"},{"type":"text","text":prompt}]}],
                    tokenize=False,add_generation_prompt=True)
                for i in range(0,len(pairs),args.batch):
                    batch = pairs[i:i + args.batch]
                    values = model.predict(base, [v for _,v in batch])
                    for (key,_), result in zip(batch, values, strict=True):
                        idx = list(base_module["OPTIONS"].values()).index(result["choice"])
                        result["choice"] = labels[idx]
                        answers.setdefault(key, {}).setdefault(question, []).append(result)
        temp = target.with_suffix("." + uuid4().hex + ".partial")
        temp.write_text(json.dumps(dict(metadata=meta, predictions=answers), allow_nan=False), encoding="utf-8")
        temp.rename(target)


if __name__ == "__main__":
    main()
