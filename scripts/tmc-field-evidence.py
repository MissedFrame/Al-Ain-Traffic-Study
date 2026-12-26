"""Prepare one Studio input for --field-evidence with the local field worker.

Use the vision-openvino environment. This produces draft evidence only. The
backend independently verifies the full Studio receipts and observation PTS
during recount. No footage or model results are sent outside the workstation.
"""

import argparse
from contextlib import closing
from hashlib import file_digest, sha256
import json
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "vision")]


def _request(run):
    from vision.field_worker import local_segment

    media = local_segment(str(run / "retained-input.mp4"))
    status = run / "status.json"
    if status.is_symlink() or not 0 < status.stat().st_size <= 1024**2:
        raise ValueError("Missing or oversized Studio status.")
    doc = json.loads(status.read_bytes())
    receipt = doc["retention"]
    if not (
        doc["run_id"] == run.name
        and doc["state"] == "completed"
        and doc["drain_state"] == "drained"
        and type(doc["accepted_frames"]) is int
        and doc["accepted_frames"] == doc["processed_frames"] > 0
        and doc["rejected_frames"] == 0
        and doc["journal_pending"] == 0
        and re.fullmatch("[0-9a-f]{64}", doc.get("worker_trace_sha256") or "")
        and media.stat().st_size == receipt["bytes"] > 0
        and receipt["sha256"] == doc["input_sha256"]
    ):
        raise ValueError("Use one completed Studio run with retained media and trace digest.")
    with media.open("rb") as f:
        if file_digest(f, "sha256").hexdigest() != doc["input_sha256"]:
            raise ValueError("Retained video digest mismatch.")
    return doc["accepted_frames"], dict(
        camera_id="tmc",
        epoch=run.name,
        sequence=0,
        path=str(media),
        sha256=doc["input_sha256"],
        duration_seconds=receipt["duration_seconds"],
        scene_profile="dense_precision",
    )


def prepare(run, output):
    from vision.field_worker import load_engine

    run, output = Path(run).absolute(), Path(output).absolute()
    if output.is_symlink() or output.exists() or output.resolve().is_relative_to(run.resolve()):
        raise ValueError("Choose a new evidence directory outside the Studio run.")
    frames, request = _request(run)
    with closing(load_engine(requests=3, compact_prepare=True)) as engine:
        result = engine.process(request)
    if result["frames"] != frames or "frame_geometry" not in result or (frames, request) != _request(run):
        raise ValueError("Incomplete field geometry or changed input. No evidence written.")
    result["session_uvh_samples"] = result["uvh_samples"]
    raw = json.dumps(result, separators=(",", ":"), allow_nan=False).encode()
    if len(raw) > 32 * 1024**2:
        raise ValueError("Result exceeds the supported single-clip size.")
    manifest = dict(
        sha=request["sha256"],
        frames=frames,
        samples=result["uvh_samples"],
        session=result["session_id"],
        seconds=request["duration_seconds"],
        result_sha256=sha256(raw).hexdigest(),
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as temp:
        folder = Path(temp) / "evidence"
        folder.mkdir()
        (folder / "000.json").write_bytes(raw)
        (folder / "complete.json").write_text(json.dumps([manifest]), encoding="utf-8")
        folder.rename(output)
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        report = prepare(args.run, args.output)
    except (KeyError, OSError, TypeError, ValueError, RuntimeError) as exc:
        parser.error(str(exc))
    print(json.dumps(report))
