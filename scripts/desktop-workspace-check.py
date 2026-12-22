"""Windows acceptance test for completed local GPU pilots. Never edit a source campaign."""
import argparse
from hashlib import sha256
import json
import shutil
import socket
import subprocess
from uuid import UUID, uuid4
from zipfile import ZipFile

import httpx

from desktop_validation import ROOT, isolated_config, load_config, recorder_args, session


def check_project(client, state, selections):
    api = "/api/desktop/projects"
    draft = client.get(api + "/template").raise_for_status().json()
    draft["plan"]["project_id"] = "QA-001"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        draft["settings"]["relay_port"] = sock.getsockname()[1]
    for i, camera in enumerate(draft["settings"]["cameras"], 1):
        camera["main"] = f"rtsp://user:TEST_ONLY@127.0.0.1:19555/cam{i:02}"
    draft["settings"]["cameras"][0]["scene_profile"] = "dense_recovery"
    draft["settings"]["cameras"][1]["scene_profile"] = "hsr_precision"
    draft["plan"]["sites"][0].update(latitude=24.5, longitude=54.2, field_notes="QA log")
    scope = client.post(api + "/validate", json=draft).raise_for_status().json()
    assert scope["full_scope"] and (scope["links"], scope["turning"], scope["weaving"]) == (22, 6, 2)
    assert client.post(api, json=draft).status_code == 201
    assert client.post(api, json=draft).status_code == 409
    library = client.get(api).raise_for_status()
    assert "TEST_ONLY" not in library.text and len(library.json()["entries"]) == 1
    project = state / "projects/QA-001"
    created = load_config(project)
    assert created.cameras[0].scene_profile == "dense_recovery"
    assert created.cameras[1].scene_profile == "hsr_precision"
    assert all(c.scene_profile is None for c in created.cameras[2:])
    site = json.loads((project / "hsr.json").read_bytes())["sites"][0]
    assert (site["latitude"], site["longitude"], site["field_notes"]) == (24.5, 54.2, "QA log")
    assert not (project / "field.sqlite3").exists()
    client.post(api + "/QA-001/open", json={}).raise_for_status()
    assert selections == [project]
    return project


def inspect_evidence(client, cid):
    base = "/api/field/" + cid
    shifts = client.get(base + "/shifts").raise_for_status().json()["items"]
    sid = next(s["shift_id"] for s in shifts if not s["incomplete"])
    studio = base + "/studio"
    page = client.get(studio, params={"shift_id": sid, "filter": "all"}).raise_for_status().json()
    assert page["scope"]["camera_id"] == cid and page["total"] == page["scope"]["tracks"]
    assert page["items"], f"{cid} has no tracks to test"
    item = page["items"][0]
    path = f"{studio}/{item['epoch']}/{item['seq']}"
    params = {"shift_id": sid, "sha": item["sha"]}
    clip = client.get(path, params=params, headers={"range": "bytes=0-31"})
    assert clip.status_code == 206 and len(clip.content) == 32 and b"ftyp" in clip.content
    assert client.get(path, params=dict(params, sha="0"*64)).status_code == 409
    frame = client.get(path + "/frame", params=dict(params, index=item["frame_index"])).raise_for_status()
    assert frame.content.startswith(b"\xff\xd8") and frame.content.endswith(b"\xff\xd9")
    counts = dict(tracks=page["total"], crossings=page["scope"]["events"],
                  unknown=page["unknown"], unknown_crossings=page["unknown_crossings"])
    print(cid, counts, flush=True)
    return counts, (base, sid, next((i for i in page["items"] if i["eligible"]), None))


def decision_check(client, me, base, sid, item):
    # Synthetic correction in the disposable copy only.
    label = "LV" if item["automatic"] == "UNKNOWN" else "UNKNOWN"
    body = dict(shift_id=sid, session_id=item["session_id"], track_id=item["track_id"],
                revision=item["revision"], label=label, reviewer="synthetic")
    assert client.post(base + "/review", json=body).raise_for_status().json()["revision"] == 1
    assert client.post(base + "/review", json=body).status_code == 409
    page = client.get(base + "/studio", params={"shift_id": sid, "filter": "reviewed"}).raise_for_status().json()
    saved, = page["items"]
    assert (saved["manual"], saved["automatic"], saved["revision"]) == (label, item["automatic"], 1)
    assert saved["revisions"][0]["reviewer"] == me["reviewer"]
    log = client.get("/api/desktop/access/audit").raise_for_status()
    assert "TEST_ONLY" not in log.text
    outcomes = {(e["action"], e["outcome"]) for e in log.json()["items"]}
    assert {("review.save", "success"), ("review.save", "failed"), ("project.create", "success"),
            ("project.create", "failed"), ("project.open", "success")} <= outcomes


def window(desk, folder, pane, *args):
    report = folder / (pane + ".json")
    code = desk.launch("--" + pane, "--smoke", report, "--timeout", 110, *args, timeout=130)
    if code or not report.is_file():
        raise RuntimeError(f"Windows {pane} check failed ({code}). Inspect {report}")
    result = json.loads(report.read_bytes())
    assert result["passed"]
    print("Windows", pane, "passed", flush=True)
    return result


def compare_clips(pilot, run):
    """Compare a completed two-clip export with a fresh field-compare.py run."""
    def fingerprint(value):
        return sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()

    baseline = json.loads((ROOT / "output/field-comparisons" / f"{run}.json").read_bytes())
    checks = {}
    for index in (0, 1):
        cid = f"cam{index+1:02}"
        ref, = [r for r in baseline["runs"] if r["profile"] == "default" and r["input_index"] == index]
        data = json.loads((pilot / f"{cid}-evidence.ndjson").read_bytes())
        assert data["sha"] == baseline["inputs"][index]["sha256"]
        result = data["result"]
        tracks = sorted(result["tracks_detail"], key=lambda t: t["track_id"])
        decisions = [(t["track_id"], t["study_class"], t["reason"], t["supporting_views"]) for t in tracks]
        actual = dict(effective_profile=result["profile"], class_counts=result["counts"],
                      decision_sha256=fingerprint(decisions), crossings_sha256=fingerprint(result["events"]),
                      movements_sha256=fingerprint(result["movements"]), gate_events_sha256=fingerprint(result["gate_events"]),
                      **{k: result[k] for k in ("frames", "tracks", "movement_counts", "movement_quality")})
        checks[cid] = {k: ref[k] == value for k, value in actual.items()}
        print("Direct production comparison", cid, checks[cid], flush=True)
        assert all(checks[cid].values())
    return {"comparison_id": str(run), "match": checks}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pilot", type=UUID, help="Completed local test UUID under output/field-pilots")
    parser.add_argument("--compare", type=UUID, help="Optional fresh default HSR comparison for the two archived clips")
    args = parser.parse_args()
    pilot = ROOT / "output/field-pilots" / str(args.pilot)
    cfg = load_config(pilot)
    if (not __debug__ or pilot.resolve() != pilot or not isolated_config(cfg)
            or not (pilot / "pilot-hsr.zip").is_file()):
        raise ValueError("Use a completed isolated desktop simulation")
    folder = ROOT / "output/desktop-workspace-checks" / str(uuid4())
    if folder.resolve() != folder:
        raise ValueError("Use a local output folder")
    print("Workspace check:", folder, flush=True)
    state, home = folder / "state", folder / "snapshot"
    home.mkdir(parents=True)
    for name in ("cameras.json", "hsr.json", "field.sqlite3"):
        shutil.copyfile(pilot / name, home / name)
    shutil.copytree(pilot / "recordings", home / "recordings")
    selections = []
    results = {}
    with session(home, state_dir=state, select=selections.append) as desk, httpx.Client(
        base_url=f"http://127.0.0.1:{desk.port}", headers=desk.headers(), trust_env=False, timeout=180
    ) as client:
        me = client.get("/api/desktop/me").raise_for_status().json()
        assert me["role"] == "admin" and me["sid"].startswith("S-1-")
        project = check_project(client, state, selections)
        decisions = []
        for camera in cfg.cameras:
            counts, candidate = inspect_evidence(client, camera.camera_id)
            results[camera.camera_id] = counts
            if candidate[-1]:
                decisions.append(candidate)
        report = window(desk, folder, "review", "--exercise-studio", "--expect-cameras", len(results))
        assert report["archives"] == len(results)
        with ZipFile(folder / "review.zip") as archive:
            assert archive.testzip() is None and archive.namelist()
        decision_check(client, me, *decisions[0])
        window(desk, folder, "access")
    with session(project, state_dir=state) as desk, httpx.Client(
        base_url=f"http://127.0.0.1:{desk.port}", headers=desk.headers(), trust_env=False, timeout=180
    ) as client:
        window(desk, folder, "projects", "--project", project.name)
        stopped = False
        try:
            client.post("/api/desktop/recorder/start", json={}).raise_for_status()
            info = client.get("/api/field").raise_for_status().json()
            assert info["online"] and len(info["cameras"]) == 8
            assert all(not c["desired_running"] for c in info["cameras"])
            assert not client.get("/api/field/hsr").raise_for_status().json()["scheduler_enabled"]
            client.post("/api/desktop/recorder/stop", json={}).raise_for_status()
            stopped = True
            assert not client.get("/api/field").raise_for_status().json()["online"]
        finally:
            if not stopped:
                subprocess.run(recorder_args("stop", project), timeout=110)
        print("Project supervisor started disarmed and stopped", flush=True)
    summary = dict(pilot=pilot.name, cameras=results, playback=report["archives"], revision_conflict=True,
                   windows_attribution=True, audit=True, project=project.name)
    if args.compare:
        summary.update(compare_clips(pilot, args.compare))
    (folder / "passed.json").write_text(json.dumps(summary, indent=2))
    print("Workspace checks passed", flush=True)


if __name__ == "__main__":
    main()
