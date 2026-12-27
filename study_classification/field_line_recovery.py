"""Second-pass line review for overhead, side-on and time-lapse footage."""

from bisect import bisect_right
from collections import Counter
import gzip
import json
from math import hypot, log
from statistics import median

from study_classification import field_gate_recovery as gate
from study_classification import field_line_views as roofs
from study_classification.field_continuity import load_paths

POLICY = "field_line_review_v1"


def aerial_rows(result, file):
    with gzip.open(file, "rt", encoding="utf8") as stream:
        if json.loads(stream.readline()) != roofs.metadata(result):
            raise ValueError("Wrong overhead recording, detector or line")
        for n in range(1, result["frames"] + 1):
            row = json.loads(stream.readline())
            if not isinstance(row, list) or len(row) != 3 or row[0] != n:
                raise ValueError("Missing overhead frame")
            yield row
        if (
            json.loads(stream.readline()) != dict(decoded=result["frames"], sampled=result["frames"])
            or stream.read()
        ):
            raise ValueError("Incomplete overhead pass")


def aerial_cost(path, b):
    a = path[-1]
    dt = (b.us - a.us) / 1e6
    dx = b.x - a.x
    dy = b.bottom - a.bottom
    if not 0 < dt <= 0.95 or abs(dx) > 0.72 * a.width or abs(dy) > 0.014 + 0.24 * dt:
        return None
    shape = abs(log(b.width / a.width)) + abs(log(b.height / a.height))
    if shape > 0.78:
        return None
    if len(path) > 2:
        v = path[max(0, len(path) - 6)]
        scale = (b.us - a.us) / (a.us - v.us)
        vx = (a.x - v.x) * scale
        vy = (a.bottom - v.bottom) * scale
        if dt > 0.23 and (dy * vy <= 0 or abs(dy - vy) > 0.045 + 0.06 * dt):
            return None
        dx -= max(-0.005, min(0.005, vx))
        dy -= vy
    color = sum(abs(i - j) for i, j in zip(a.texture, b.texture)) / 48
    return hypot(dx / a.width, dy / (a.height + 0.04 * dt)) + 0.42 * shape + color / 83 + dt * 0.5


def link(rows, cost, max_us):
    live = []
    for us, boxes in rows:
        active = []
        for path in live:
            if us - path[-1].us > max_us:
                yield path
            else:
                active.append(path)
        matches = gate.assignment(active, boxes, cost, 2.35)
        taken = set()
        for index, j in matches:
            active[index].append(boxes[j])
            taken.add(j)
        live = active + [[box] for j, box in enumerate(boxes) if j not in taken]
    yield from live


def roof_tracks(line, frames, *, oblique=False):
    classes = {"car": "LV", "motorcycle": "MC", "truck": "HV", "bus": "HV", "van": "MV"}
    margin = 0.12 if oblique else 0.04

    def rows():
        for n, us, raw in frames:
            points = []
            for label, score, left, top, r, b, tex in raw:
                if not (0 <= left < r <= 1 and 0 <= top < b <= 1 and 0.35 <= score <= 1 and len(tex) == 96):
                    raise ValueError("Bad overhead box")
                x = (left + r) / 2
                if not line[0] - margin < x < line[2] + margin or abs(b - line[1]) > 0.245:
                    continue
                points.append(
                    gate.Observation(
                        n,
                        us,
                        x,
                        b,
                        r - left,
                        b - top,
                        classes.get(label, "UNKNOWN"),
                        score,
                        bytes.fromhex(tex),
                    )
                )
            yield us, points

    yield from link(rows(), aerial_cost, 250000 if oblique else 950000)


def roof_crossing(line, path):
    left, y, right, _ = line
    for j, (a, b) in enumerate(zip(path, path[1:]), 1):
        if not 0 < b.us - a.us <= 950000 or (a.bottom < y) == (b.bottom < y):
            continue
        f = (y - a.bottom) / (b.bottom - a.bottom)
        x = a.x + f * (b.x - a.x)
        if not left <= x <= right:
            continue
        sign = 1 if b.bottom > a.bottom else -1
        before = path[max(0, j - 10) : j]
        after = path[j : j + 10]
        if min(len(before), len(after)) < 2 or len(before) + len(after) < 8:
            continue
        if (
            min(median((y - p.bottom) * sign for p in before), median((p.bottom - y) * sign for p in after))
            < 0.006
        ):
            continue
        if b.us - a.us > 200000:
            # Refuse to bridge a second lane, a stopped car, or an inconsistent reversal.
            if abs(a.x - b.x) > 0.5 * min(a.width, b.width) or abs(log(a.height / b.height)) > 0.35:
                continue
            if (a.bottom - before[0].bottom) * sign < 0.003 or (after[-1].bottom - b.bottom) * sign < 0.005:
                continue
        us = round(a.us + (b.us - a.us) * f)
        pts = [p for p in path if abs(p.us - us) <= 1100000]
        label = gate.vote(pts, False)
        if sum(p.score >= 0.68 for p in pts) < 5:
            continue
        return gate.Crossing(us, x, (a.width + b.width) / 2, a, b, label, pts)


def side_runs(line, paths, used):
    """Find uncounted approaches and exits moving left to right."""
    x, y, _, end = line
    for key, path in paths.items():
        if key in used:
            continue
        # Start from the same bottom center used by the passage engine.
        for side in (-1, 1):
            band = [
                p
                for p in path
                if y <= p.box[3] <= end
                and 0.002 < (p.x - x) * side < (0.36 if side > 0 else 0.13)
                and p.w > 0.045
            ]
            if not band:
                continue
            anchor = band[0] if side == 1 else max(band, key=lambda p: p.x)
            group = [p for p in band if 0 <= (p.us - anchor.us) * side <= 650000]
            if len(group) < 3 or group[-1].x - group[0].x < 0.018:
                continue
            if anchor.x < x - 0.08:
                continue
            yield side, key, group


def side_pairs(line, paths, events):
    x, y, _, end = line
    used = {key for e in events for key in (e["track_id"], e.get("source_id"))}
    runs = list(side_runs(line, paths, used))
    exits = sorted((post[0].us, key, post) for side, key, post in runs if side == 1)
    times = [t for t, _, _ in exits]
    counted = sorted(e["elapsed_us"] for e in events if e["direction"] == "positive_to_negative")
    pairs = []
    for side, left, pre in runs:
        if side != -1:
            continue
        a = pre[-1]
        for _, right, post in exits[bisect_right(times, a.us) : bisect_right(times, a.us + 950000)]:
            b = post[0]
            dt = (b.us - a.us) / 1e6
            if not 0 < dt <= 0.95 or not 0.04 < (b.x - a.x) / dt < 0.72:
                continue
            if abs(b.box[1] - a.box[1]) > 0.13 or abs(b.box[3] - a.box[3]) > 0.27:
                continue
            f = (x - a.x) / (b.x - a.x)
            us = round(a.us + (b.us - a.us) * f)
            bottom = a.box[3] + f * (b.box[3] - a.box[3])
            next_event = bisect_right(counted, us - 650000)
            if not y < bottom < end or (next_event < len(counted) and counted[next_event] < us + 650000):
                continue
            pairs.append((left, right, us, pre, post, bottom))
    uses = Counter(key for pair in pairs for key in set(pair[:2]))
    for pair in pairs:
        if uses[pair[0]] == uses[pair[1]] == 1:
            yield pair


def supports(point, views):
    def match(box):
        return (
            box.score >= 0.48
            and abs(point.x - box.x) < 0.32 * point.w
            and abs(point.box[1] - (box.bottom - box.height)) < 0.07
            and abs(point.box[3] - box.bottom) < 0.09
            and 0.5 < box.width / point.w < 1.8
        )

    candidates = [p for p in views.get(point.frame, []) if match(p)]
    return candidates[0] if len(candidates) == 1 else None


def side_evidence(line, paths, events, views):
    x = line[0]
    for left, right, us, pre, post, bottom in side_pairs(line, paths, events):
        a, b = pre[-1], post[0]
        # A larger nearer vehicle must actually cover this portion of the line.
        covers = [
            v
            for n in range(a.frame + 1, b.frame)
            for v in views.get(n, [])
            if v.score >= 0.6
            and abs(v.x - x) < v.width / 2
            and v.width > 0.20
            and v.bottom > bottom + 0.13
            and v.bottom - v.height < max(a.box[3], b.box[3])
        ]
        before = [p for q in pre if (p := supports(q, views))]
        after = [p for q in post if (p := supports(q, views))]
        yield left, right, us, pre, post, bottom, covers, before, after


def rider_candidate(line, before, after, blocks):
    left, y, right, _ = line
    if len(before) < 2 or len(after) < 2:
        return
    a, b = before[-1], after[0]
    gap = b.frame - a.frame
    if not (1 <= gap <= 4 and 0 < b.us - a.us <= 170000 and a.bottom < y <= b.bottom):
        return
    points = before[-3:] + after[:3]
    if (
        any(p.label != "MC" for p in points)
        or min(a.score, b.score) < 0.30
        or sum(p.score > 0.75 for p in points) < 4
    ):
        return
    dy = b.bottom - a.bottom
    dx = b.x - a.x
    if not 0.025 < dy < 0.2 or abs(dx) > 0.21:
        return
    f = (y - a.bottom) / dy
    x = a.x + f * dx
    if not left <= x <= right:
        return
    # Require a continuing approach and exit, even if the box at the line
    # is abbreviated. A single isolated detection is never enough.
    l0, r0 = before[-2], after[1]
    if a.bottom - l0.bottom < 0.012 or r0.bottom - b.bottom < 0.012:
        return
    if not (0.78 < b.height / a.height < 1.95 and 0.65 < b.width / a.width < 2.25):
        return
    # Avoid using the occluder as a color sample. Stable flanking boxes
    # may identify the rider when one of the two line observations is weak.
    u = l0 if a.score < 0.55 else a
    v = r0 if b.score < 0.55 else b
    if min(u.score, v.score) < 0.65:
        return
    color = sum(abs(i - j) for i, j in zip(u.texture, v.texture)) / 48
    if color > 45:
        return
    if gap > 1:
        if min(a.score, b.score) < 0.75 or abs(dx / gap) > 0.10:
            return
        if max(abs(dx / gap - (a.x - l0.x)), abs(dx / gap - (r0.x - b.x))) > 0.08:
            return
        if not any(
            a.frame < p.frame < b.frame
            and p.x - p.width / 2 < x < p.x + p.width / 2
            and p.bottom - p.height < y < p.bottom
            for p in blocks
        ):
            return
    elif abs((b.x - a.x) - (a.x - l0.x)) > 0.10 or abs((r0.x - b.x) - (b.x - a.x)) > 0.11:
        return
    return gate.Crossing(round(a.us + f * (b.us - a.us)), x, (a.width + b.width) / 2, a, b, "MC", points)


def fast_hits(line, frames):
    tracks = list(gate.trajectories(line, frames, True))
    # Only look in paths that the first time-lapse review could not count.
    free = [p for p in tracks if not gate.crossing(line, p, True)]
    blocks = [p for path in tracks for p in path if p.label not in ("MC", "UNKNOWN") and p.score >= 0.65]
    starts = {}
    for j, path in enumerate(free):
        if len(path) >= 2:
            starts.setdefault(path[0].frame, []).append((j, path))
    options = []
    for i, path in enumerate(free):
        for idx in range(2, len(path) - 1):
            hit = rider_candidate(line, path[:idx], path[idx:], blocks)
            if hit:
                options.append((i, i, hit))
        for n in range(path[-1].frame + 2, path[-1].frame + 5):
            for j, other in starts.get(n, []):
                hit = rider_candidate(line, path, other, blocks)
                if hit:
                    options.append((i, j, hit))
    uses = Counter(k for i, j, _ in options for k in {i, j})
    return [e for i, j, e in options if uses[i] == uses[j] == 1]


def side_records(line, paths, events, views):
    for left, right, us, pre, post, bottom, covers, before, after in side_evidence(
        line, paths, events, views
    ):
        # Distinct frames, not multiple boxes from the same occluder.
        if len({p.frame for p in covers}) < 3 or min(len(before), len(after)) < 3:
            continue
        # Compare median crops on each side. Partially visible boxes can
        # change shape dramatically when a truck passes in the near lane.
        colors = [
            [median(channel) for channel in zip(*(p.texture for p in group))] for group in (before, after)
        ]
        if sum(abs(a - b) for a, b in zip(*colors)) / 48 > 50:
            continue
        points = before + after
        label = gate.vote(points, False)
        if sum(p.score >= 0.65 for p in points) < 5:
            continue
        if label != "UNKNOWN" and any(
            gate.vote(group, False) not in (label, "UNKNOWN") for group in (before, after)
        ):
            label = "UNKNOWN"
        yield dict(
            elapsed_us=us,
            x=line[0],
            bottom=bottom,
            direction="positive_to_negative",
            label=label,
            frame_before=pre[-1].frame,
            frame_after=post[0].frame,
            source_ids=[left, right],
            screened_frames=sorted({p.frame for p in covers}),
            method="foreground_occlusion",
            support=support(points),
        )


def support(points):
    return [[p.frame, p.score, p.label, *[round(x, 6) for x in p.box()]] for p in points]


def rider_records(line, events, frames):
    for hit in fast_hits(line, frames):
        if any(abs(e["elapsed_us"] - hit.us) < 25000 and e["direction"] == hit.direction for e in events):
            continue
        yield dict(
            elapsed_us=hit.us,
            x=hit.x,
            bottom=line[1],
            direction=hit.direction,
            label=hit.label,
            frame_before=hit.a.frame,
            frame_after=hit.b.frame,
            screened_frames=list(range(hit.a.frame + 1, hit.b.frame)),
            method="rider_gap" if hit.b.frame - hit.a.frame > 1 else "rider_flanks",
            support=support(hit.points),
        )


def add_records(control, paths, proposals):
    original = control["events"]
    next_id = max([*paths, *[e["track_id"] for e in original]], default=0) + 1
    events = list(original)
    records = []
    for item in sorted(proposals, key=lambda e: e["elapsed_us"]):
        records.append(dict(item, action="added", track_id=next_id))
        events.append(
            dict(
                track_id=next_id,
                elapsed_us=item["elapsed_us"],
                frame_before=item["frame_before"],
                frame_after=item["frame_after"],
                direction=item["direction"],
                trial=item["label"],
                crossing_index=1,
                reason=item["method"],
            )
        )
        next_id += 1
    return sorted(events, key=lambda e: e["elapsed_us"]), records


def aerial_review(line, paths, control, frames, *, approach=None):
    runs = roof_tracks(line, frames, oblique=approach is not None)
    hits = [hit for path in runs if (hit := roof_crossing(line, path))]
    if approach is not None:
        # A truck roof alone cannot distinguish a small delivery truck from
        # a heavy vehicle. Retain the passage and defer that class to review.
        hits = [hit for hit in hits if hit.direction == approach and hit.b.us - hit.a.us <= 150000
                and len(hit.points) >= 10 and hit.label != "UNKNOWN"]
        for hit in hits:
            if hit.label == "HV":
                hit.label = "UNKNOWN"
    trial = gate.fuse(control, paths, hits, False)
    # A weak ambiguous view over the zebra stripes can interrupt a long
    # sequence of clear roofs. Never override an existing known class.
    by_id = {e["track_id"]: e for e in trial["events"] if e["trial"] == "UNKNOWN"}
    for q in trial["evidence"]:
        q.update(method="overhead_crop", bottom=line[1])
        if q["action"] != "confirmed" or q["track_id"] not in by_id or q["shared"] < 5 or q["label"] != "LV":
            continue
        event = by_id[q["track_id"]]
        if (
            event["direction"] != q["direction"]
            or sum(e["track_id"] == q["track_id"] for e in trial["events"]) != 1
        ):
            continue
        strong = [s for s in q["support"] if s[1] >= 0.70]
        if (
            len(strong) >= 10
            and all(s[2] == "LV" for s in strong)
            and min(
                sum(s[0] <= q["frame_before"] for s in strong), sum(s[0] >= q["frame_after"] for s in strong)
            )
            >= 3
        ):
            event.update(pre_gate="UNKNOWN", trial="LV")
            q.update(action="classified")
    return trial["events"], trial["evidence"]


def review(result, previous, control, trace, file, mode, *, wide_file=None, detect_side=None, approach=None):
    from study_classification import field_continuity
    from study_classification.field_vehicle_views import digest

    line = result["line"]
    if (
        control["policy"] != (gate.POLICY if mode == "riders" else field_continuity.POLICY)
        or control["source"] != result["source_info"]["sha256"]
        or control["session"] != result["session_id"]
        or control["frames"] != result["frames"]
        or control["line"] != line
        or control["trace"] != result["counter_replay"]["observations_sha256"]
    ):
        raise ValueError("Mismatched baseline")
    if (mode == "riders") != (wide_file is not None):
        raise ValueError("A second scale is only used for time-lapse riders")
    paths, _, _ = load_paths(result, previous, trace)
    for link in control["links"]:
        paths[link["left"]] += paths[link["right"]]
    if mode == "side":
        aliases = {link["right"] for link in control["links"]}
        stitched = {k: p for k, p in paths.items() if k not in aliases}
        # Side evidence can only confirm a pair of observed fragments.
        # CLI callers still validate their supplied observations in full.
        if detect_side is not None:
            if next(side_pairs(line, stitched, control["events"]), None) is None:
                return dict(control, policy=POLICY, previous_policy=control["policy"], mode=mode,
                            line_evidence=[], line_counts={}, skip_reason="no_side_pairs")
            detect_side()
    if mode == "aerial" or (mode == "dense" and approach is not None):
        rows = gate.synchronized(aerial_rows(result, file), trace)
        events, records = aerial_review(line, paths, control, rows, approach=approach)
    elif mode in ("riders", "side"):
        frames = gate.read_frames(result, file, vertical=mode == "side")
        meta = next(frames)
        if meta["stride"] != 1 or meta.get("wide") or meta.get("skip_samples", 0):
            raise ValueError("Expected full-rate observations")
        if mode == "riders":
            extra = gate.read_frames(result, wide_file)
            other = next(extra)
            if (
                not other.get("wide")
                or other["stride"] != 1
                or other.get("skip_samples", 0)
                or control.get("fast") is not True
            ):
                raise ValueError("Expected wide time-lapse observations")
            if control.get("observations_sha256") != digest(file) or control.get("wide_sha256") != digest(
                wide_file
            ):
                raise ValueError("Use the same observations as the first recovery")
            rows = gate.synchronized(gate.combined(frames, extra, meta), trace)
            proposals = rider_records(line, control["events"], rows)
        else:
            views = {
                n: gate.observations(line, n, us, raw, vertical=True)
                for n, us, raw in gate.synchronized(frames, trace)
            }
            proposals = side_records(line, stitched, control["events"], views)
        events, records = add_records(control, paths, proposals)
    else:
        raise ValueError("Unknown camera review mode")
    return dict(
        control,
        policy=POLICY,
        previous_policy=control["policy"],
        mode=mode,
        events=events,
        counts=dict(Counter(e["trial"] for e in events)),
        line_evidence=records,
        line_counts=dict(Counter(e["action"] for e in records)),
    )
