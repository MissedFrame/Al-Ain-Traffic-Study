"""Reconstruct confirmed historical boxes on CPU only, checked against the closed test library."""

import argparse
from collections import defaultdict, OrderedDict
from contextlib import closing, nullcontext
from hashlib import file_digest, sha256
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import sys
from tempfile import NamedTemporaryFile
from time import monotonic
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts"), str(ROOT / "vision"), str(ROOT / "backend/src")]
from dataset_tools.paths import _absolute_path_without_reparse as checked
from traffic_api.field_media_archive import _regular, sealed_preview
from traffic_api.field_profile import CAMERA_ID_PATTERN, scene_options
from traffic_api.field_movements import survey_settings
from vision.field_geometry import iter_geometry

DATA_ROOT = ROOT.parent.parent if (ROOT / ".workstation").is_file() and ROOT.parent.name == "versions" else ROOT
LIBRARY = DATA_ROOT / "data/desktop/test-runs"
CAMERA = re.compile(CAMERA_ID_PATTERN)
MAX_FILE = 9 * 1024**2


def check(valid, message):
    if not valid:
        raise ValueError(message)


def uuid(text):
    check(isinstance(text, str) and str(UUID(text)) == text, "Invalid overlay ID")
    return text


def read(path, limit=MAX_FILE):
    check(0 < _regular(path).st_size <= limit, "Invalid overlay input size")
    return json.loads(path.read_bytes())


def sessions(home, camera=None):
    checked(home)
    run = read(home / "run.json", 4096)
    check(run["id"] == uuid(home.name), "Mismatched test run")
    config = read(home / "cameras.json", 65536)
    cameras = {c["camera_id"] for c in config["cameras"]}
    check(not config.get("archive") and all(
        url.startswith("rtsp://127.0.0.1:") for c in config["cameras"]
        for url in (c["main"], c.get("sub")) if url
    ), "Require isolated simulation copies")
    db_path = home / "field.sqlite3"
    _regular(db_path)
    for suffix in ("-journal", "-wal", "-shm"):
        other = home / ("field.sqlite3" + suffix)
        if os.path.lexists(other):
            _regular(other)
    result = defaultdict(list)
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        check(db.execute("SELECT updated FROM service WHERE id=1").fetchone()[0] == 0, "Active recording")
        for record in db.execute("SELECT camera,epoch,seq,sha,seconds,line,state,result FROM segments ORDER BY id"):
            row = dict(record)
            cid = row["camera"]
            if camera and cid != camera:
                continue
            check(cid in cameras and CAMERA.fullmatch(cid) and row["state"] == "done", "Unsealed camera")
            uuid(row["epoch"])
            check(type(row["seq"]) is int and row["seq"] >= 0 and re.fullmatch("[a-f0-9]{64}", row["sha"]),
                  "Invalid segment identity")
            check(math.isfinite(row["seconds"]) and row["seconds"] > 0, "Invalid segment duration")
            saved = row["result"] = json.loads(row["result"])
            check((saved["camera_id"], saved["epoch"], saved["sequence"]) == (cid, row["epoch"], row["seq"]),
                  "Saved segment mismatch")
            result[uuid(saved["session_id"])].append(row)
    check(result, "No matching sessions")
    return result.values()


def source(home, row):
    return Path(sealed_preview(home / "recordings" / row["camera"], row["epoch"], row["seq"], row["sha"]))


def parity(saved, actual):
    for key in ("frames", "session_frames", "tracks", "crossings"):
        check(saved[key] == actual[key], "Mismatched " + key)
    fields = ("first_frame", "last_frame", "label", "last_box", "crossings", "gate_events", "movements")
    found = {t["track_id"]: t for t in actual["tracks_detail"]}
    check(len(found) == len(saved["tracks_detail"]) == len(actual["tracks_detail"]), "Track count mismatch")
    for old in saved["tracks_detail"]:
        item = found.pop(old["track_id"], None)
        check(item is not None, "Track ID mismatch")
        for key in fields:
            if key in old or key in ("first_frame", "last_frame", "label"):
                check(old[key] == item.get(key), f"Track {old['track_id']} disagrees on {key}")
    for name in ("events", "movements", "gate_events"):
        if name in saved:
            def project(rows):
                return [{k: v for k, v in event.items() if k != "study_class"} for event in rows]
            check(project(saved[name]) == project(actual[name]), "Mismatched " + name)


def options(row):
    saved = row["result"]
    profile = saved.get("profile", {})
    check(profile.get("detector_backend", "openvino") == "openvino", "Only CPU OpenVINO replay supported")
    requests = profile.get("requests", 1)
    check(type(requests) is int and requests in (1, 2, 3), "Unsupported CPU request count")
    scene = profile.get("scene_profile")
    survey = {**survey_settings({"movement": saved.get("movement_config")}), **scene_options(scene)}
    return requests, scene, survey


def cache_key(rows):
    """Classification-only changes never alter detector or motion-tracker behavior."""
    key = []
    for row in rows:
        saved = row["result"]
        requests, scene, survey = options(row)
        tracker = scene if scene in ("dense", "overhead", "overhead_precision") else "normal"
        # Two and three requests use identical THROUGHPUT FP32 CPU compilation.
        # One request selects LATENCY and must keep a separate cache identity.
        key.append([row["sha"], row["seconds"], row["line"], saved.get("detector_sha256"),
                    requests > 1, tracker, survey.get("movement")])
    return sha256(json.dumps(key, sort_keys=True, allow_nan=False).encode()).digest()


def verify_geometry(rows, payloads):
    first = {}
    previous = -1
    expected_us = 0
    for row, data in zip(rows, payloads, strict=True):
        d = row["result"]
        start = d["session_frames"] - d["frames"] + 1
        check(data["first_frame"] == start and data["frames"] == d["frames"], "Geometry range mismatch")
        last = {}
        interval = 1
        for fid, elapsed, boxes in iter_geometry(data):
            check(elapsed > previous and (fid != start or elapsed == expected_us), "Invalid presentation timestamps")
            if fid != start:
                interval = elapsed - previous
            previous = elapsed
            for tid, x0, y0, x1, y1 in boxes:
                first.setdefault(tid, fid)
                last[tid] = (fid, [x0, y0, x1, y1])
        check(len(last) == len(d["tracks_detail"]), "Geometry ID set mismatch")
        for t in d["tracks_detail"]:
            tid = t["track_id"]
            end, box = last.pop(tid)
            check(first[tid] == t["first_frame"] and end == t["last_frame"], "Track span mismatch")
            check(t.get("last_box", box) == box, "Stored geometry and replay disagree")
        expected_us += round(row["seconds"] * 1_000_000)
        if expected_us <= previous:
            expected_us = previous + interval


class Detector:
    def __init__(self, *, frame_cache=False):
        self.loaded = {}
        self.cache = OrderedDict()
        self.cache_bytes = self.reused = 0
        self.frames = None
        if frame_cache:
            from overlay_detection_cache import FrameCache
            self.frames = FrameCache()

    def checked_session(self, home, rows):
        try:
            return self._checked_session(home, rows)
        except ValueError:
            if self.frames is None:
                raise
            # Recover from cache-dependent discrepancies with one fresh detector
            # and tracker. Require the same complete parity checks before publishing.
            print(rows[0]["camera"], rows[0]["result"]["session_id"],
                  "retrying without caches after failed verification", flush=True)
            return Detector()._checked_session(home, rows)

    def _checked_session(self, home, rows):
        key = cache_key(rows)
        if key in self.cache:
            outputs = self.cache[key]
            for row, out in zip(rows, outputs, strict=True):
                with source(home, row).open("rb") as f:
                    check(file_digest(f, "sha256").hexdigest() == row["sha"], "Changed cached input")
                parity(row["result"], out)
            self.cache.move_to_end(key)
            self.reused += sum(out["frames"] for out in outputs)
        else:
            outputs = list(self.replay(home, rows))
        payloads = [o["frame_geometry"] for o in outputs]
        verify_geometry(rows, payloads)
        if key not in self.cache:
            self.cache[key] = outputs
            self.cache_bytes += sum(len(json.dumps(v)) for v in outputs)
            while self.cache_bytes > 192 * 1024**2:
                _, evicted = self.cache.popitem(last=False)
                self.cache_bytes -= sum(len(json.dumps(v)) for v in evicted)
        return payloads

    def replay(self, home, rows):
        from vision import field_worker as worker, worker as tracking
        from vision.field_overhead import OverheadDetector, DIGEST
        requests, scene, survey = options(rows[0])
        overhead = scene in ("overhead", "overhead_precision")
        key = (overhead, requests)
        if key not in self.loaded:
            if overhead:
                self.loaded[key] = DIGEST, OverheadDetector(ROOT, requests)
            else:
                weights, digest = worker.verified_detector(ROOT)
                self.loaded[key] = digest, worker._load_detector(tracking, weights, requests, "openvino")
        model, detector = self.loaded[key]
        first = rows[0]
        state = worker.CameraState(first["camera"], first["epoch"], worker.counting_line(json.loads(first["line"])), survey)
        for row in rows:
            saved = row["result"]
            check(options(row) == (requests, scene, survey) and saved.get("detector_sha256", model) == model,
                  "Mismatched detector or scene")
            state.sequence = row["seq"]
            frame_key = (model, requests > 1)
            adapter = self.frames.stream(worker, frame_key) if self.frames and not overhead else nullcontext()
            with source(home, row).open("rb") as f, adapter:
                check(file_digest(f, "sha256").hexdigest() == row["sha"], "Changed input recording")
                f.seek(0)
                out = worker.replay_geometry(
                    state, f, row["seconds"], None if overhead else detector,
                    requests=requests, overhead=detector if overhead else None,
                )
                f.seek(0)
                check(file_digest(f, "sha256").hexdigest() == row["sha"], "Recording changed during replay")
            parity(saved, out)
            yield out


def target(home, row):
    check(CAMERA.fullmatch(row["camera"]) and uuid(row["epoch"]) and type(row["seq"]) is int
          and row["seq"] >= 0, "Invalid sidecar path")
    folder = checked(home)
    for part in ("overlays", row["camera"], row["epoch"]):
        folder = folder / part
        folder.mkdir(exist_ok=True)
        checked(folder)
    return folder / f"{row['seq']}.json"


def publish(path, item):
    if os.path.lexists(path):
        check(read(path) == item, "Different sidecar already present")
        return
    data = json.dumps(item, allow_nan=False, separators=(",", ":")).encode()
    check(len(data) <= MAX_FILE, "Oversized overlay")
    temp = NamedTemporaryFile(dir=checked(path.parent), delete=False)
    stage = Path(temp.name)
    try:
        with temp:
            temp.write(data)
        if os.name == "nt":
            stage.rename(path)  # Atomic and exclusive on Windows.
        else:
            path.hardlink_to(stage)
    finally:
        stage.unlink(missing_ok=True)


def envelope(row, data):
    return dict(version=1, camera=row["camera"], epoch=row["epoch"], seq=row["seq"], sha=row["sha"],
                session_id=row["result"]["session_id"], frame_geometry=data)


def complete(home, rows):
    paths = [target(home, row) for row in rows]
    if not all(os.path.lexists(p) for p in paths):
        return False
    payloads = []
    for row, path in zip(rows, paths, strict=True):
        item = read(path)
        check(item == envelope(row, item["frame_geometry"]), "Sidecar identity mismatch")
        with source(home, row).open("rb") as f:
            check(file_digest(f, "sha256").hexdigest() == row["sha"], "Archived source changed")
        payloads.append(item["frame_geometry"])
    verify_geometry(rows, payloads)
    return True


def rebuild(home, rows, detector, *, skip_complete=False):
    first = rows[0]
    cursor = 0
    for idx, row in enumerate(rows):
        check(all(row[k] == first[k] for k in ("camera", "epoch", "line")) and row["seq"] == first["seq"] + idx,
              "Invalid session continuity")
        check(row["result"]["session_id"] == first["result"]["session_id"] and options(row) == options(first),
              "Mismatched session or detector")
        cursor += row["result"]["frames"]
        check(cursor == row["result"]["session_frames"], "Incomplete session")
    if skip_complete and complete(home, rows):
        return 0
    payloads = detector.checked_session(home, rows)
    for row, geometry in zip(rows, payloads, strict=True):
        publish(target(home, row), envelope(row, geometry))
    return cursor


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--run", type=uuid, action="append")
    group.add_argument("--all", action="store_true")
    group.add_argument("--featured", action="store_true")
    parser.add_argument("--camera")
    parser.add_argument("--frame-cache", action="store_true", help="Cache exact decoded CPU detector inputs")
    parser.add_argument("--skip-complete", action="store_true", help="Verify existing sessions before skipping")
    args = parser.parse_args()
    checked(LIBRARY)
    names = args.run or []
    if not names:
        runs = [read(checked(f) / "run.json", 4096) for f in checked(LIBRARY).iterdir() if not f.name.startswith(".")]
        names = [uuid(r["id"]) for r in sorted(runs, key=lambda r: r["order"]) if args.all or r["order"] < 8]
    detector = Detector(frame_cache=args.frame_cache)
    failed = 0
    for name in names:
        home = LIBRARY / name
        try:
            groups = sessions(home, args.camera)
        except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as exc:
            failed += 1
            print(name, "unavailable", type(exc).__name__, str(exc), flush=True)
            continue
        for rows in groups:
            started = monotonic()
            first = rows[0]
            try:
                count = rebuild(home, rows, detector, skip_complete=args.skip_complete)
                mode = "legacy spans" if any("last_box" not in t for r in rows for t in r["result"]["tracks_detail"]) else "boxes"
                action = f"replayed {count} frames" if count else "already complete"
                status = f"{action}, verified {mode}, total reused {detector.reused}"
                if detector.frames:
                    status += f", cache {detector.frames.hits} hits / {detector.frames.misses} misses"
            except (ValueError, KeyError, OSError, RuntimeError, TypeError, sqlite3.Error) as exc:
                failed += 1
                status = f"skipped {type(exc).__name__} {exc}"
            print(name, first["camera"], first["result"]["session_id"], status,
                  f"{monotonic()-started:.3f}s", flush=True)
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(main())
