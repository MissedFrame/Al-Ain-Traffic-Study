"""Single-recording field analysis with lossless observations for automatic review."""
from __future__ import annotations

import gzip
import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from uuid import uuid4

from backend.src.traffic_api.field_recording import review_batch, scene_for
from study_classification.field_vehicle_views import digest, observations
from vision.field_geometry import FrameGeometry
from vision.field_state import VEHICLE_LABELS
from vision.field_worker import _fit_geometry, local_segment


def write_json(path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, separators=(",", ":"), allow_nan=False), encoding="utf8")
    tmp.replace(path)


def inspect_clip(filename):
    import av

    path = local_segment(str(Path(filename).absolute()))
    with av.open(str(path), options={"protocol_whitelist": "file", "enable_drefs": "0"}) as media:
        stream = media.streams.video[0]
        elapsed = (
            float(stream.duration * stream.time_base)
            if stream.duration and stream.time_base
            else media.duration / av.time_base
            if media.duration
            else None
        )
        if elapsed is None or not math.isfinite(elapsed) or not 0 < elapsed <= 86400:
            raise ValueError("Clip requires a positive known duration up to 24 hours")
        descriptor = dict(
            name=path.name,
            sha256=digest(path),
            duration_seconds=elapsed,
            declared_frames=stream.frames or None,
            dimensions=[stream.width, stream.height],
            frame_rate=float(stream.average_rate) if stream.average_rate else None,
        )
    return path, descriptor


def analyze_primary(engine, video, line, scene, folder, *, progress=None, request=None):
    """A fresh session per file. The worker never accepts a trace path over its wire protocol."""
    started = perf_counter()
    video, info = inspect_clip(video)
    folder.mkdir(parents=True, exist_ok=False)
    trace = folder / "frames.gz"
    count = 0
    previous = -1

    def record(us, meta):
        nonlocal count, previous
        count += 1
        if count != meta["frame_id"] or us <= previous:
            raise ValueError("Recording frame sequence or clock changed")
        previous = us
        boxes = [
            [int(o["track_id"].rsplit(":", 1)[1]), int(o["confirmed"]), *o["box"]]
            for o in meta["objects"]
            if o["observed"] and o["label"] in VEHICLE_LABELS
            and o["box"][0] < o["box"][2] and o["box"][1] < o["box"][3]
        ]
        out.write(json.dumps([us, boxes], separators=(",", ":"), allow_nan=False) + "\n")
        if progress and count % 300 == 1:
            progress(count, perf_counter() - started)

    if request is None:
        request = dict(camera_id="recording", epoch=str(uuid4()), sequence=0, line=line,
                       scene_profile=scene, path=str(video), duration_seconds=info["duration_seconds"],
                       sha256=info["sha256"])
    elif request["sha256"] != info["sha256"]:
        raise ValueError("Recording changed before analysis")
    with gzip.open(trace, "wt", encoding="utf8", compresslevel=1) as out:
        result = engine.process(request, observation_sink=record)
    if (count != result["frames"] or result["session_frames"] != count
            or info["declared_frames"] not in (None, count) or result["crossings"] != len(result["events"])):
        raise ValueError("Incomplete recording or inconsistent crossing count")
    result.pop("frame_geometry", None)
    result.update(line=line, source_info=info, counter_replay=dict(
        observations_sha256=digest(trace), repeat_policy="clear_before_return"))
    result["seconds"] = perf_counter() - started
    write_json(folder / "primary.json", result)
    return result


def _additional_tracks(final, tracks):
    """Add only measured observations. Never interpolate a box between detections."""
    extra = defaultdict(list)
    for item in (*final.get("evidence", ()), *final.get("line_evidence", ())):
        if item["action"] != "added":
            continue
        tid = item["track_id"]
        support = sorted(item["support"])
        if not support or tid in tracks:
            raise ValueError("Missing or conflicting recovery evidence")
        for frame, _, _, *box in support:
            if not 1 <= frame <= final["frames"]:
                raise ValueError("Observation outside recording")
            extra[frame].append((tid, box))
        tracks[tid] = dict(track_id=tid, label="vehicle", label_consistent=False,
                           observed_frames=len(support), supporting_views=len(support),
                           first_frame=support[0][0], last_frame=support[-1][0],
                           last_box=[round(x, 6) for x in support[-1][3:]],
                           study_class=item["label"], reason=item.get("method", "gate_recovery"))
    return extra


def reviewed_result(folder):
    """Reconcile track and event tables for Review Studio, its overlays and CSV exports."""
    primary = folder / "primary.json"
    result = json.loads(primary.read_bytes())
    final = json.loads((folder / "final.json").read_bytes())
    classes = json.loads((folder / "review/classes.json").read_bytes())
    meta = final["automatic"]
    if (meta["input_sha256"] != digest(primary) or classes["input_sha256"] != meta["input_sha256"]
            or final["source"] != result["source_info"]["sha256"]
            or final["trace"] != result["counter_replay"]["observations_sha256"]
            or final["session"] != result["session_id"] or classes["session"] != final["session"]
            or classes["source"] != final["source"] or final["line"] != result["line"]
            or final["frames"] != result["frames"] or scene_for(meta["mode"], result["line"]) != result["scene_profile"]):
        raise ValueError("Recording evidence mismatch")
    tracks = {t["track_id"]: t for t in result["tracks_detail"]}
    if len(tracks) != len(classes["tracks"]) or tracks.keys() != {t["track"] for t in classes["tracks"]}:
        raise ValueError("Incomplete recording decisions")
    for decision in classes["tracks"]:
        track = tracks[decision["track"]]
        if track["study_class"] != decision["trial"]:
            if track["study_class"] != "UNKNOWN":
                raise ValueError("Automatic review changed a known vehicle")
            track.update(study_class=decision["trial"], reason=decision["reason"],
                         supporting_views=decision.get("support", 0))
    extra = _additional_tracks(final, tracks)
    events = []
    indexes = Counter()
    for event in sorted(final["events"], key=lambda e: e["elapsed_us"]):
        tid, label = event["track_id"], event["trial"]
        if (tid not in tracks or type(event["elapsed_us"]) is not int or event["elapsed_us"] < 0
                or not 1 <= event["frame_before"] < event["frame_after"] <= final["frames"]
                or event["direction"] not in ("positive_to_negative", "negative_to_positive")):
            raise ValueError("Invalid crossing evidence")
        track = tracks[tid]
        if track["study_class"] != label:
            if indexes[tid] or track["study_class"] != "UNKNOWN":
                raise ValueError("Contradictory crossing labels")
            track.update(study_class=label, reason="crossing_" + event["reason"])
        indexes[tid] += 1
        ev = {k: v for k, v in event.items() if k != "trial"}
        ev.update(crossing_index=indexes[tid], study_class=label)
        events.append(ev)
    for tid, track in tracks.items():
        track["crossings"] = indexes[tid]
    labels = ("LV", "MV", "HV", "MC", "3W", "UNKNOWN")
    counts = Counter(t["study_class"] for t in tracks.values())
    crossings = Counter(e["study_class"] for e in events)
    if crossings != Counter(final["counts"]) or counts.keys() - set(labels):
        raise ValueError("Invalid automatic counters")
    geometry = FrameGeometry(first_frame=1)
    for frame, us, boxes in observations(result, folder / "frames.gz"):
        geometry.append(us, [(tid, box) for tid, *box in boxes] + extra.get(frame, []))
    if geometry.raw is not None and geometry.frames != result["frames"]:
        raise ValueError("Incomplete observations")
    result["automatic_review"] = dict(
        meta, primary_crossing_counts=result["crossing_counts"], primary_counts=result["counts"],
        links=final["links"], rejected=final["rejected"], recovery_policy=final["policy"],
    )
    result.update(tracks_detail=list(tracks.values()), tracks=len(tracks), events=events, crossings=len(events),
                  counts={k: counts[k] for k in labels}, crossing_counts={k: crossings[k] for k in labels},
                  seconds=result["seconds"] + meta["review_seconds"])
    result.pop("frame_geometry_error", None)
    result.update(geometry.export())
    _fit_geometry(result)
    return result


def analyze_import(engine, request):
    """Complete a single local import while the engine still holds its GPU reservation."""
    line, mode = request["line"], request["recording_review"]
    scene = scene_for(mode, line)
    if (request.get("sequence") != 0 or request.get("scene_profile") != scene
            or request.get("checkpoint_enabled") or request.get("movement")):
        raise ValueError("Expected one independent recording with a matching scene")
    with TemporaryDirectory(prefix="field-review-") as work:
        folder = Path(work) / "session"
        analyze_primary(engine, request["path"], line, scene, folder, request=request)
        review_batch([dict(folder=str(folder), video=request["path"], mode=mode)])
        return reviewed_result(folder)
