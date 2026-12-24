"""Verify potential three-wheelers with localized, one-to-one UVH-26 observations."""

from collections import defaultdict
from pathlib import Path
import json

from study_classification.field_vehicle_views import digest, observations
from study_classification.uvh26_detector import ASSETS, CHECKPOINT
from study_classification.uvh26_matching import match_frame
from study_classification.uvh26_revised import compare_queries

BODY = "three_wheeler"
LABEL = "3W"
RAW = "Three-wheeler"
POLICY = "field_3w_v1"
WEIGHTS = ASSETS[CHECKPOINT][1]


def crossing_views(result, previous, video, archive, body_scorer, directory):
    """Look around the line for direct evidence of a suspected three-wheeler."""
    from study_classification.field_vehicle_views import collect
    from study_classification.field_wheel_body import observation

    crossed = {e["track_id"] for e in result.get("events", ())}
    targets = {
        r["track"]
        for r in previous["tracks"]
        if r["track"] in crossed and r["trial"] == "UNKNOWN" and r["body"] == BODY
    }
    if not targets:
        return {}
    directory = Path(directory)
    index = collect(
        video, result, directory, archive=archive, recovery_ids=targets, crossing_window_us=600_000
    )
    output = directory / "body.json"
    body_scorer.run(directory, output)
    scores = json.loads(output.read_text(encoding="utf8"))
    if (
        scores["weights"] != previous["body_sha256"]
        or scores["index"] != digest(directory / "views.json")
        or scores["session"] != previous["session"]
        or scores["source"] != previous["source"]
    ):
        raise ValueError("Different body model or crossing views")
    extra = defaultdict(list)
    for v in index["views"]:
        row = observation(v, scores["scores"][v["name"]], [], overhead=False)
        extra[v["track"]].append(dict(row, at_line=True))
    return extra


def candidates(result, first, previous, line_views=None):
    """Use one observation per instant. Review every unknown crossing, including controls."""
    original = {t["track_id"]: t for t in result["tracks_detail"]}
    baseline = {v["track"]: v for v in first["tracks"]}
    if any(
        p["source"] != result["source_info"]["sha256"] or p["session"] != result["session_id"]
        for p in (first, previous)
    ):
        raise ValueError("Different media or session")
    if (
        len(original) != len(previous["tracks"])
        or set(baseline) != set(original)
        or {v["track"] for v in previous["tracks"]} != set(original)
    ):
        raise ValueError("Different track inventory")
    events = defaultdict(list)
    for event in result.get("events", ()):
        events[event["track_id"]].append(event["elapsed_us"])
    selected = {}
    for row in previous["tracks"]:
        k = row["track"]
        if row["trial"] != "UNKNOWN":
            continue
        if original[k]["study_class"] != "UNKNOWN" or baseline[k]["trial"] != "UNKNOWN":
            raise ValueError("Incompatible previous class")
        views = {v["frame"]: v for v in baseline[k]["views"]}
        views.update({v["frame"]: v for v in row["views"]})
        if not (
            events[k]
            or row["body"] == BODY
            or any(v["body"] == BODY for v in views.values())
            or original[k]["reason"] == "unmapped_vehicle_type"
        ):
            continue

        def rank(v):
            distance = min((abs(t - v["us"]) for t in events[k]), default=0)
            return (distance > 1_250_000, -v["quality"], distance, v["frame"])

        keep = []
        for v in sorted(views.values(), key=rank):
            if v["cover"] <= 0.30 and all(abs(v["us"] - s["us"]) >= 60_000 for s in keep):
                keep.append(v)
            if len(keep) == 5:
                break
        for v in (line_views or {}).get(k, ()):
            if v["track"] != k or not any(abs(t - v["us"]) <= 600_000 for t in events[k]):
                raise ValueError("Observation outside the crossing window")
            if v["cover"] <= 0.30 and all(abs(v["us"] - s["us"]) >= 60_000 for s in keep):
                keep.append(v)
        if len(keep) >= 2:
            selected[k] = sorted(keep, key=lambda v: v["frame"])
    return selected


def _context(image, boxes, key):
    """Retain competing vehicles in the crop, in the same coordinates as the detector."""
    h, w = image.shape[:2]
    x, y, b, z = boxes[key]
    scale = max((b - x) * w, (z - y) * h)
    width = min(w, max(520, round(4.2 * scale)))
    height = min(h, max(420, round(3.5 * scale)))
    left = min(w - width, max(0, round(((x + b) * w - width) / 2)))
    top = min(h - height, max(0, round(((y + z) * h - height) / 2)))
    local = {}
    for k, (x, y, b, z) in boxes.items():
        a, c = max(0.0, (x * w - left) / width), max(0.0, (y * h - top) / height)
        b, z = min(1.0, (b * w - left) / width), min(1.0, (z * h - top) / height)
        if a < b and c < z:
            local[k] = (a, c, b, z)
    return image[top : top + height, left : left + width].copy(), local


def _images(video, result, archive, selected, *, context=_context):
    import av

    if digest(video) != result["source_info"]["sha256"]:
        raise ValueError("Wrong recording")
    by_frame = defaultdict(list)
    for k, views in selected.items():
        for v in views:
            by_frame[v["frame"]].append((k, v))
    count = 0
    with av.open(str(video)) as stream:
        channel = stream.streams.video[0]
        channel.thread_count = 4
        trace = observations(result, archive, recover=True)
        for frame, (fid, us, rows) in zip(stream.decode(channel), trace, strict=True):
            count += 1
            requested = by_frame.pop(fid, [])
            if not requested:
                continue
            rgb = frame.to_ndarray(format="rgb24")
            boxes = {k: bb for k, *bb in rows}
            for key, v in requested:
                if v["us"] != us or boxes.get(key) != v["box"]:
                    raise ValueError("Crop does not match frame geometry")
                image, local = context(rgb, boxes, key)
                yield key, v, image, local
    if count != result["frames"] or by_frame:
        raise ValueError("Missing recording frames")


def verify_views(
    result,
    first,
    previous,
    video,
    archive,
    detector,
    target,
    batch_size=12,
    progress=None,
    *,
    line_views=None,
):
    selected = candidates(result, first, previous, line_views)
    return verify_selection(result, video, archive, selected, detector, target, batch_size, progress)


def verify_selection(result, video, archive, selected, detector, target, batch_size=12, progress=None):
    from itertools import islice

    if not 1 <= batch_size <= 32:
        raise ValueError("Invalid batch size")
    source = _images(video, result, archive, selected)
    matches = []
    total = sum(map(len, selected.values()))
    while batch := list(islice(source, batch_size)):
        raw = detector.predict_query_evidence([item[2] for item in batch])
        for (key, view, _, boxes), queries in zip(batch, raw, strict=True):
            detections = compare_queries(queries)[1]
            found = match_frame(boxes, detections).get(key)
            matches.append(
                dict(
                    track=key,
                    frame=view["frame"],
                    us=view["us"],
                    raw=found.raw_label if found else None,
                    confidence=round(found.confidence, 6) if found else 0.0,
                    overlap=round(found.overlap, 6) if found else 0.0,
                )
            )
        if progress:
            progress(len(matches), total)
    report = dict(
        source=result["source_info"]["sha256"],
        session=result["session_id"],
        weights=WEIGHTS,
        policy=POLICY,
        device=detector.provenance["device"],
        frames=result["frames"],
        matches=matches,
    )
    with Path(target).open("x", encoding="utf8") as handle:
        json.dump(report, handle, allow_nan=False)
    return report


def _separated(views, n, span_us):
    return len(views) >= n and views[-1]["us"] - views[0]["us"] >= span_us


def decision(track, previous, views, matches, event_times):
    """Only promote an unknown when body and localized UVH evidence agree."""
    if previous["trial"] != "UNKNOWN":
        return "retained"
    if len(views) != len(matches) or any(
        v["frame"] != m["frame"] or v["us"] != m["us"] or m["track"] != track["track_id"]
        for v, m in zip(views, matches)
    ):
        raise ValueError("Three-wheeler evidence is not aligned")
    if any(b["frame"] <= a["frame"] or b["us"] - a["us"] < 60_000 for a, b in zip(views, views[1:])):
        raise ValueError("Repeated three-wheeler view")
    if any(not 0 <= m[k] <= 1 for m in matches for k in ("confidence", "overlap")):
        raise ValueError("Invalid detector scores")
    body = [v for v in views if v["body"] == BODY and v["score"] >= 0.60 and v["margin"] >= 0.25]
    hits = [m for m in matches if m["raw"] == RAW and m["confidence"] >= 0.60 and m["overlap"] >= 0.50]
    if not hits or not body:
        return "no_corroboration"
    if any(m["raw"] not in (None, RAW) and m["confidence"] >= 0.55 and m["overlap"] >= 0.50 for m in matches):
        return "competing_detector_label"
    if any(v["body"] != BODY and v["score"] >= 0.75 for v in views):
        return "competing_body"
    if previous["body"] not in (None, BODY) or track["reason"] in (
        "car_to_heavy_vehicle",
        "motorcycle_family_conflict",
        "supplemental_conflict",
    ):
        return "prior_conflict"
    if any(m["us"] < 0 for m in hits) or not any(m["frame"] >= track["first_frame"] for m in hits):
        return "unconfirmed"
    common = {v["frame"] for v in body} & {m["frame"] for m in hits}
    if not common:
        return "no_shared_view"
    if any(not any(abs(m["us"] - t) <= 1_250_000 for m in hits) for t in event_times):
        return "missing_near_crossing"
    if previous["reason"] == "possible_id_switch":
        # A gap may hide a change of vehicle. Require corroboration close
        # to each crossing and sustained support across the selected views.
        if (
            not _separated(hits, 3, 300_000)
            or not _separated(body, 3, 300_000)
            or len(common) < 2
            or any(v["body"] != BODY for v in views)
            or any(not any(abs(m["us"] - t) <= 600_000 for m in hits) for t in event_times)
        ):
            return "ambiguous_track"
    if (
        _separated(hits, 2, 120_000)
        and _separated(body, 2, 120_000)
        and len(views) >= 3
        and max(m["confidence"] for m in hits) >= 0.75
        and max(v["score"] for v in body) >= 0.80
    ):
        return "three_wheeler_consensus"
    # A scarce detection needs three highly consistent body views plus a
    # precise same-frame match. An unmapped vote alone is never sufficient.
    if (
        previous["body"] == BODY
        and len(hits) == 1
        and hits[0]["confidence"] >= 0.90
        and hits[0]["overlap"] >= 0.65
        and _separated(body, 3, 180_000)
        and len(body) == len(views)
        and min(v["score"] for v in body) >= 0.9
    ):
        return "three_wheeler_strong_body"
    return "limited_support"


def apply_three_wheelers(result, first, previous, evidence, *, line_views=None):
    """Produce a separate 3W bucket with the exact original IDs and crossing times."""
    from collections import Counter

    selected = candidates(result, first, previous, line_views)
    if (
        evidence["source"] != previous["source"]
        or evidence["session"] != previous["session"]
        or evidence["frames"] != result["frames"]
        or evidence["policy"] != POLICY
        or evidence["weights"] != WEIGHTS
    ):
        raise ValueError("Different three-wheeler model or recording")
    by_track = defaultdict(list)
    for match in evidence["matches"]:
        by_track[match["track"]].append(match)
    if set(by_track) != set(selected):
        raise ValueError("Incomplete candidate set")
    raw = {t["track_id"]: t for t in result["tracks_detail"]}
    times = defaultdict(list)
    for e in result.get("events", ()):
        times[e["track_id"]].append(e["elapsed_us"])
    rows = []
    for previous_row in previous["tracks"]:
        key = previous_row["track"]
        row = dict(previous_row, pre_3w=previous_row["trial"])
        if key in selected:
            matches = by_track[key]
            outcome = decision(raw[key], previous_row, selected[key], matches, times[key])
            row["three_wheeler_check"] = outcome
            if outcome in ("three_wheeler_consensus", "three_wheeler_strong_body"):
                row.update(
                    trial=LABEL,
                    reason=outcome,
                    body=BODY,
                    stage="three_wheeler",
                    support=sum(
                        m["raw"] == RAW and m["confidence"] >= 0.60 and m["overlap"] >= 0.50 for m in matches
                    ),
                    views=[dict(v, uvh=m) for v, m in zip(selected[key], matches, strict=True)],
                )
        rows.append(row)
    lookup = {t["track"]: t["trial"] for t in rows}
    events = [dict(e, trial=lookup[e["track_id"]]) for e in result.get("events", ())]

    def totals(labels):
        counts = Counter(labels)
        return {k: counts[k] for k in ("LV", "MV", "HV", "MC", LABEL, "UNKNOWN")}

    return dict(
        previous,
        policy=POLICY,
        previous_policy=previous["policy"],
        tracks=rows,
        events=events,
        three_wheeler_sha256=WEIGHTS,
        three_wheeler_device=evidence["device"],
        trial_counts=totals(lookup.values()),
        trial_crossing_counts=totals(e["trial"] for e in events),
    )
