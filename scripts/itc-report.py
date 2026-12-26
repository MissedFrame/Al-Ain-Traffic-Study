"""Reconcile the saved ITC recognition passes and write a local, provisional review package."""
import argparse
import csv
from hashlib import sha256
import json
from pathlib import Path
import re
import runpy
import sys
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from study_classification.itc_decision import CODES, recognize
from study_classification.itc_integrity import integrity_flags
from study_classification.itc_vision import REVISIONS
from study_classification.itc_metrics import summarize

SCRIPTS = ROOT / "scripts"


def put(path, value):
    tmp = path.with_suffix("." + uuid4().hex + ".partial")
    tmp.write_text(value, encoding="utf-8")
    tmp.replace(path)


def save_csv(path, fields, rows):
    from io import StringIO
    data = StringIO(newline="")
    writer = csv.DictWriter(data, fieldnames=fields, extrasaction="ignore",lineterminator="\n")
    writer.writeheader()
    for row in rows:
        cells = {}
        for field in fields:
            value = row[field]
            if isinstance(value, list):
                value = " | ".join(map(str,value))
            if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
                value = "'" + value
            cells[field] = value
        writer.writerow(cells)
    put(path,data.getvalue())


def file_code(script):
    return sha256((SCRIPTS / script).read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def source(base, path, weights):
    camera = path.stem
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", camera):
        raise ValueError("Invalid camera ID")
    source = json.loads((base / "evidence" / path.name).read_bytes())
    raw = source["result"]
    if raw["camera_id"] != camera or raw["epoch"] != source["sha256"]:
        raise ValueError("Different source recording")
    flags = integrity_flags(raw)
    tracks = {row["track_id"]: row for row in raw["tracks_detail"]}
    data = path.read_bytes()
    rows = json.loads(data)
    if len(rows) != len(tracks) or set(tracks) != {r["track_id"] for r in rows}:
        raise ValueError("Incomplete track set")
    layers = []
    for folder, script in (("predictions","itc-predict.py"), ("commercial","itc-commercial.py"),
                           ("chassis-views","itc-chassis.py")):
        expected = sha256(data).hexdigest()
        data = (base / folder / path.name).read_bytes()
        layer = json.loads(data)
        meta = layer["metadata"]
        if folder == "predictions":
            if (meta["tracks_sha256"] != expected or meta["models"] != REVISIONS
                    or meta["model_code"] != runpy.run_path(str(SCRIPTS / script))["signature"]()):
                raise ValueError("Unexpected image model or changed track file")
        elif meta["input_sha256"] != expected or meta["script_sha256"] != file_code(script):
            raise ValueError("Unexpected inspection version or changed model inputs")
        layers.append(layer["predictions"])
    images, commercial, chassis = layers
    keys = {r["id"] for r in rows}
    if set(images) != keys or not set(chassis) <= set(commercial) <= keys:
        raise ValueError("Mismatched model records")
    if sum(r["crossings"] for r in rows) != raw["crossings"]:
        raise ValueError("Crossing count differs from the field replay")
    for r in rows:
        key, tid = r["id"], r["track_id"]
        rec = tracks[tid]
        if (key != f"{camera}-{tid:03d}" or r["camera"] != camera or r["crossed"] != bool(r["crossings"])
                or any(r[k] != rec[k] for k in ("itc_auto", "label", "itc_reason", "crossings"))
                or r["native_votes"] != json.loads(rec["native_votes"])):
            raise ValueError("Different native observations")
        for v in r["views"]:
            expected_path = f"crops/{camera}/{key}-{v['frame']:06d}.jpg"
            if v["path"] != expected_path or sha256((base / expected_path).read_bytes()).hexdigest() != v["sha256"]:
                raise ValueError("Untrusted or modified track image")
        item = weights.pop(key, None)
        if item and item["source_sha256"] != source["sha256"]:
            raise ValueError("Weight evidence for different recording")
        r.update(recognize(r, images[key], commercial.get(key, []), chassis.get(key, {}), flags[tid],
                           item["gross_kg"] if item else None))
        r.update(source_sha256=source["sha256"], weight_evidence=item["reference"] if item else "",
                 gross_kg=item["gross_kg"] if item else None)
    info = dict(camera=camera,sha256=source["sha256"],frames=raw["frames"],duration_seconds=source["duration_seconds"],
                line=source["line"],tracks=len(rows),events=raw["crossings"], model_evidence_sha256=sha256(data).hexdigest())
    return rows, info


def read_weights(path):
    records = {}
    if path:
        with path.open(encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f, strict=True):
                if (set(row) != {"id","source_sha256","gross_kg","reference"} or row["id"] in records
                        or not row["reference"].strip() or not row["gross_kg"].isdecimal()
                        or not 0 < int(row["gross_kg"]) <= 100000):
                    raise ValueError("Invalid or duplicate gross weight evidence")
                records[row["id"]] = dict(row, gross_kg=int(row["gross_kg"]))
    return records


def load_references(paths):
    result = {}
    for path in paths:
        cohort = "random" if "random" in path.name else "wide" if "wide" in path.name else "crossing"
        with path.open(encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f, strict=True):
                if (set(row) != {"id","visual","notes"} or row["id"] in result
                        or row["visual"] not in (*CODES,"VAN_LIKE","TRUCK_UNCLEAR","NON_VEHICLE","UNCLEAR","OTHER")):
                    raise ValueError("Invalid or duplicate visual reference")
                result[row["id"]] = dict(row,cohort=cohort)
    return result


def main():
    from study_classification.itc_review_page import render
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--weights", type=Path, help="Optional independently verified gross vehicle weight CSV")
    parser.add_argument("--visual", type=Path, nargs="+", default=[], help="Blinded visual reference CSVs for comparison")
    args = parser.parse_args()
    base = args.input.resolve(strict=True)
    weights = read_weights(args.weights)
    rows, cameras = [], []
    for path in sorted((base / "tracks").glob("*.json")):
        items, info = source(base, path, weights)
        rows.extend(items)
        cameras.append(info)
    if not cameras or weights or len({c["sha256"] for c in cameras}) != len(cameras):
        raise ValueError("Missing tracks, duplicate recording or unmatched weight records")
    # References are read only after completing every prediction.
    summary = summarize(rows, cameras, load_references(args.visual))
    summary["method"] = {
        "unit":"Confirmed track ID within each clip. A physical vehicle may have multiple tracks.",
        "comparison":"Visual proposals include predictions held for checking. Unassigned counts as a miss.",
        "eligibility":"Known visual classes, excluding identity switches and van weight without proof.",
        "review":"Union of classification checks, tracking checks and any additional audit flags.",
        "coverage":"No independent inventory of missed vehicles. Accuracy of vehicle detection is unmeasured."
    }
    rows.sort(key=lambda r: (not bool(r["audit_hold"]),not r["crossed"], r["camera"], r["track_id"]))
    fields = ("id","camera","track_id","crossed","crossings","frames","itc_auto","prediction","candidate",
              "manual_review","model_review","audit_hold","reason","flags","class_review","tracking_review","reviewed_output",
              "body","commercial_choice","construction","axle_hint","axle_count","usable_views",
              "gross_kg","weight_evidence","visual","valid_reference","notes","cohort","source_sha256")
    save_csv(base / "vehicles.csv", fields, rows)
    save_csv(base / "manual-review.csv", fields, (r for r in rows if r["manual_review"]))
    save_csv(base / "crossing-review.csv", fields, (r for r in rows if r["manual_review"] and r["crossed"]))
    save_csv(base / "by-camera.csv", tuple(summary["cameras"][0].keys()), summary["cameras"])
    save_csv(base / "per-class.csv",
             ("code","reference","correct","called","unassigned","wrong","recall","precision"),summary["per_class"])
    if not (base / "blind-template.csv").exists():
        save_csv(base / "blind-template.csv", ("id","visual","notes"),
                 (dict(id=r["id"],visual="",notes="") for r in sorted(rows,key=lambda r:r["id"])))
    put(base / "summary.json", json.dumps(summary, indent=2, allow_nan=False))
    put(base / "review.html", render(rows,summary))
    print(json.dumps(summary["counts"], indent=2))
    print("Local review:", base / "review.html")


if __name__ == "__main__":
    main()
