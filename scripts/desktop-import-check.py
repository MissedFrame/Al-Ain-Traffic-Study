"""Exercise MP4 upload, Windows analysis, verified playback and export in a fresh disposable library."""
from argparse import ArgumentParser
from contextlib import contextmanager
import json
from pathlib import Path
import shutil
import subprocess
import time
from uuid import UUID, uuid4
from zipfile import ZipFile

import httpx

from desktop_validation import ROOT, digest, load_config, recorder_args, session

API = "/api/desktop/imports"


@contextmanager
def connected(home, state, select=None):
    with session(home, state_dir=state, select=select) as desk, httpx.Client(
        base_url=f"http://127.0.0.1:{desk.port}", headers=desk.headers(), trust_env=False, timeout=360
    ) as client:
        yield desk, client


def upload(client, path, baseline):
    expected = digest(path)
    assert expected == baseline["sha"]
    with path.open("rb") as stream:
        response = client.post(API, params={"name": path.name, "sha256": expected, "line": "0.03,0.5,0.97,0.5"},
                               headers={"Content-Type": "video/mp4", "Content-Length": str(path.stat().st_size)},
                               content=stream)
    item = response.raise_for_status().json()
    assert response.status_code == 201 and str(UUID(item["id"], version=4)) == item["id"]
    assert item["sha256"] == item["media_sha256"] == expected == digest(path)
    assert item["frames"] == baseline["result"]["frames"]
    assert item in client.get(API).raise_for_status().json()["entries"]
    client.post(f"{API}/{item['id']}/open", json={}).raise_for_status()
    return item


def compare(baseline, current):
    old, new = baseline["result"], current["result"]
    def decisions(result):
        # A standalone import has a counting line but no survey movement gates.
        return sorted((t["track_id"], t["study_class"], t["reason"], t["supporting_views"],
                       t["first_frame"], t["last_frame"]) for t in result["tracks_detail"])

    checks = {key: old[key] == new[key] for key in (
        "frames", "profile", "tracks", "counts", "events", "crossings", "crossing_counts", "uvh_samples",
    )}
    checks.update(source_sha256=baseline["sha"] == current["sha"], decisions=decisions(old) == decisions(new))
    return checks


def analyze(desk, client, home, folder, length, baseline, item):
    cfg = load_config(home)
    if (home.resolve() != home or home.parent != folder / "state/imports" or home.name != item["id"]
            or (home / "field.sqlite3").exists() or cfg.archive or cfg.workers or not cfg.local_worker
            or len(cfg.cameras) != 1 or cfg.cameras[0].main != f"rtsp://127.0.0.1:1/offline/{home.name}"):
        raise ValueError("Expected one new, private, offline recording")
    assert client.post("/api/field/control", json={"camera_id": "all", "action": "record"}).status_code == 409
    assert client.get(API).raise_for_status().json()["entries"]
    finished = False
    start = time.monotonic()
    try:
        client.post(API + "/analyze", json={}).raise_for_status()
        while time.monotonic() - start < 1500:
            fleet = client.get("/api/field").raise_for_status().json()
            row, = fleet["cameras"]
            analysis = row["analysis"]
            if not fleet["online"] or row["desired_running"] or analysis["failed"]:
                raise RuntimeError("Check the imported recording and its local analysis worker")
            if analysis["enabled"] and analysis["frames"] and not analysis["pending"]:
                break
            time.sleep(.5)
        else:
            raise TimeoutError("Imported video analysis did not finish")
        elapsed = round(time.monotonic()-start, 2)
        data = client.get("/api/field/cam01/export").raise_for_status().content
        (folder / f"{length}-evidence.ndjson").write_bytes(data)
        current = json.loads(data)
        assert current["state"] == "done"
        checks = compare(baseline, current)
        print(f"{length}s parity", checks, flush=True)
        client.post("/api/desktop/recorder/stop", json={}).raise_for_status()
        finished = True
        assert not client.get("/api/field").raise_for_status().json()["online"]
    finally:
        if not finished:
            subprocess.run(recorder_args("stop", home), timeout=110)
    # Test persisted evidence after the actual recorder has exited.
    shifts = client.get("/api/field/cam01/shifts").raise_for_status().json()["items"]
    shift, = shifts
    review = client.get("/api/field/cam01/studio", params={
        "shift_id": shift["shift_id"], "filter": "all"
    }).raise_for_status().json()
    result = current["result"]
    assert review["total"] == result["tracks"] and review["unknown"] == result["counts"]["UNKNOWN"]
    overlay = client.get(f"/api/field/cam01/studio/{current['epoch']}/{current['seq']}/overlay",
                         params={"shift_id": shift["shift_id"], "sha": current["sha"]}).raise_for_status().json()
    assert overlay["source"] == "recorded" and overlay["timing_verified"] and overlay["mode"] == "full"
    assert len(overlay["pts_us"]) == result["frames"]
    assert {t["track_id"]: t["automatic"] for t in overlay["tracks"]} == {
        t["track_id"]: t["study_class"] for t in result["tracks_detail"]
    }
    boxes = sum(len(frame["boxes"]) for frame in overlay["frames"])
    assert boxes == result["frame_geometry"]["observations"] > 0
    name = folder / f"{length}-review.json"
    code = desk.launch("--review", "--smoke", name, "--exercise-studio", "--exercise-overlays", "--expect-cameras", "1",
                       "--timeout", "100", timeout=135)
    if code or not name.is_file():
        raise RuntimeError(f"Windows playback failed. Inspect {name}")
    report = json.loads(name.read_bytes())
    assert report["passed"] and report["archives"] == report["overlays"] == 1
    assert (report["width"], report["height"]) == (item["width"], item["height"])
    with ZipFile(name.with_suffix(".zip")) as archive:
        assert archive.namelist() and archive.testzip() is None
    summary = dict(recording=item, parity=checks, frames=result["frames"], tracks=result["tracks"],
                   counts=result["counts"], crossings=result["crossings"], unknown_crossings=review["unknown_crossings"],
                   processing_fps=analysis["processing_fps"], seconds_including_startup=elapsed,
                   native_playback=True, overlay_observations=boxes, shift_zip=True)
    (folder / f"{length}-report.json").write_text(json.dumps(summary, indent=2))
    print(f"{length}s playback and shift ZIP passed", summary["frames"], "frames", summary["tracks"],
          "tracks", summary["counts"], summary["processing_fps"], "FPS", elapsed, "s", flush=True)
    return summary


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--fixtures", type=Path, default=ROOT, help="Absolute repository root containing saved clips")
    parser.add_argument("--upload-only", action="store_true", help="Verify upload and selection without starting inference")
    args = parser.parse_args()
    if not __debug__ or not args.fixtures.is_absolute():
        parser.error("Use a normal Python session and an absolute fixture root")
    folder = ROOT / "output/desktop-import-checks" / str(uuid4())
    if folder.resolve() != folder or shutil.disk_usage(ROOT).free < 3*1024**3:
        raise ValueError("Select a local, unlinked installation with at least 3 GiB available")
    state, home = folder / "state", folder / "workspace"
    home.mkdir(parents=True)
    print("Isolated import check:", folder, flush=True)
    selected, results = [], {}
    for i, length in enumerate((90, 180), 1):
        source = args.fixtures / f"output/vision/road-traffic-demo/road-traffic-demo-first-{length}-seconds.mp4"
        expected = args.fixtures / f"output/hsr-mixed-upgrade/originals/cam{i:02}-evidence.ndjson"
        baseline = json.loads(expected.read_bytes())
        with connected(home, state, selected.append) as (_, client):
            item = upload(client, source, baseline)
            target = state / "imports" / item["id"]
            assert len(selected) == i and selected[-1] == target
            events = client.get("/api/desktop/access/audit").raise_for_status().json()["items"]
            assert any(e["action"] == "import.create" and e["outcome"] == "success"
                       and e["subject"] == item["id"] for e in events)
            print(f"Imported {length}s", item["id"], item["frames"], "frames", flush=True)
        if args.upload_only:
            results[length] = item
        else:
            with connected(target, state) as (desk, client):
                results[length] = analyze(desk, client, target, folder, length, baseline, item)
        assert digest(source) == item["sha256"]
    if not args.upload_only:
        assert all(all(row["parity"].values()) for row in results.values()), "Production parity failed"
    output = folder / ("uploads.json" if args.upload_only else "passed.json")
    output.write_text(json.dumps(results, indent=2))
    print("Validated", output, flush=True)


if __name__ == "__main__":
    main()
