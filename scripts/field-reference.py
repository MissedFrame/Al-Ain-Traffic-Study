"""Build a local observer workspace for independently enumerating crossings on a closed shift."""

import argparse
from datetime import timedelta
import hashlib
import json
from pathlib import Path
import re
import shutil
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend/src"))
from traffic_api import field_export as review, field_media_archive as archive
from traffic_api.field_store import load_config


def build(home, camera, shift, destination):
    """Copy all verified media for a shift, withholding predictions and review decisions."""
    home, destination = home.absolute(), destination.absolute()
    if home.resolve() != home or destination.resolve() != destination or destination.exists():
        raise ValueError("Use an existing local project and a new output folder without links.")
    config = load_config(home)
    if camera not in {s.camera_id for s in config.cameras}:
        raise ValueError("Select a configured camera")
    root = config.archive_root(home)
    if destination.is_relative_to(home) or destination.is_relative_to(root):
        raise ValueError("Keep observer material outside the project and archive")
    if shift is None:
        choices = review.shifts(home, camera)
        if len(choices) != 1:
            raise ValueError("Use --shift to choose one closed shift")
        shift = choices[0]["shift_id"]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", shift) or shift == "legacy":
        raise ValueError("A named non-legacy shift is required")
    with review.frozen(home, camera, shift) as (db, scope):
        coverage = review._coverage(home, camera, shift, db)
        if not scope.get("line") or coverage["gaps"] or coverage["uncovered_over_250ms"]:
            raise ValueError("Choose a contiguous shift with a counting line")
        package = {key: scope[key] for key in ("camera_id", "shift_id", "line", "start_utc", "end_utc")}
        files = []
        expected = review._utc(scope["start_utc"])
        tolerance = timedelta(microseconds=1)
        for index, item in enumerate(db.execute("SELECT * FROM media ORDER BY started,epoch,seq"), 1):
            # Field coverage reports gaps above 250 ms. An enumerated reference
            # also needs smaller gaps and overlapping clips to fail closed.
            started = review._utc(item["started"])
            if abs(started - expected) > tolerance:
                issue = "gap" if started > expected else "overlap"
                raise ValueError(f"Recording {issue} before clip {index}. Reconcile the shift first.")
            duration = timedelta(seconds=item["duration"])
            if duration <= timedelta(0):
                raise ValueError(f"Invalid duration for clip {index}")
            expected = started + duration
            path = archive._folder(root / camera, item["epoch"]) / archive._name(item["seq"])
            archive._regular(path)
            files.append((path, dict(name=f"clip-{index:05}.mp4", start=started.isoformat(),
                                     duration=item["duration"], sha256=item["sha"])))
        if abs(expected - review._utc(scope["end_utc"])) > tolerance:
            raise ValueError("Recording end differs from the shift boundary.")
    if not files:
        raise ValueError("No source media")
    destination.mkdir(parents=True, exist_ok=False)
    size = sum(path.stat().st_size for path, _ in files)
    if shutil.disk_usage(destination).free < size + config.reserve_gib * 1024**3:
        raise ValueError("Insufficient space after recording reserve")
    for path, item in files:
        digest = hashlib.sha256()
        with path.open("rb") as source, (destination / item["name"]).open("xb") as output:
            while block := source.read(1024**2):
                digest.update(block)
                output.write(block)
        if digest.hexdigest() != item["sha256"]:
            raise ValueError("Source changed. Discard the incomplete observer folder.")
    package["clips"] = [item for _, item in files]
    payload = json.dumps(package, ensure_ascii=True, allow_nan=False).replace("<", r"\u003c")
    html = Path(__file__).with_name("field-reference.html").read_text(encoding="utf-8")
    (destination / "sources.json").write_text(payload, encoding="utf-8")
    helper = Path(__file__).with_name("field-reference.cjs").read_text(encoding="utf-8")
    html = html.replace("__REFERENCE_UTILITIES__", helper)
    with (destination / "index.html").open("x", encoding="utf-8") as page:
        page.write(html.replace("__SOURCE_MANIFEST__", payload))
    return package


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--camera", required=True)
    parser.add_argument("--shift")
    parser.add_argument("--destination", type=Path, required=True)
    args = parser.parse_args()
    try:
        data = build(args.home, args.camera, args.shift, args.destination)
        print(len(data["clips"]), "verified clips. Open", args.destination.absolute() / "index.html")
    except (OSError, ValueError, review.NotReady) as exc:
        parser.error(str(exc))
