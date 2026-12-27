"""Recount a completed field trace with conservative, auditable track repairs.

Never change the original tracker or write to the live passage ledger. Clock
times are microseconds. Each repair is local to a verified recording.
"""

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import gzip
import json
from math import hypot
from typing import NamedTuple

from backend.src.traffic_api.field_movements import counting_line
from backend.src.traffic_api.passage_engine import _advance_validated, _distance
from study_classification.field_track_links import endpoint, motion_match, unambiguous, GAP_US
from study_classification.field_vehicle_views import digest

POLICY = "field_continuity_v1"
ORIGIN = datetime(2000, 1, 1, tzinfo=timezone.utc)


class Point(NamedTuple):
    us: int
    x: float
    y: float
    w: float
    h: float
    frame: int
    box: tuple


def load_paths(result, previous, trace):
    if (
        previous.get("policy") != "field_passage_review_v1"
        or previous["source"] != result["source_info"]["sha256"]
        or previous["session"] != result["session_id"]
        or result["session_frames"] != result["frames"]
        or digest(trace) != result["counter_replay"]["observations_sha256"]
    ):
        raise ValueError("Mismatched recording, segment or trace")
    tracks = {t["track_id"]: t for t in result["tracks_detail"]}
    trial = {t["track"]: t for t in previous["tracks"]}
    if (
        len(tracks) != len(result["tracks_detail"])
        or len(trial) != len(previous["tracks"])
        or tracks.keys() != trial.keys()
        or any(
            t["study_class"] != "UNKNOWN" and trial[k]["trial"] != t["study_class"] for k, t in tracks.items()
        )
        or [dict(e, trial=trial[e["track_id"]]["trial"]) for e in result["events"]] != previous["events"]
    ):
        raise ValueError("Different tracks, accepted classes or crossings in prior trial")
    paths = defaultdict(list)
    last = -1
    count = 0
    with gzip.open(trace, "rt") as stream:
        for count, line in enumerate(stream, 1):
            us, rows = json.loads(line)
            if type(us) is not int or us <= last:
                raise ValueError("Non-monotonic trace clock")
            last = us
            seen = set()
            for k, confirmed, x, y, r, b in rows:
                if (
                    type(k) is not int
                    or k in seen
                    or confirmed not in (0, 1)
                    or not (0 <= x < r <= 1 and 0 <= y < b <= 1)
                ):
                    raise ValueError("Invalid observation")
                seen.add(k)
                if k not in tracks and not confirmed:
                    continue
                if k not in tracks or confirmed != (count >= tracks[k]["first_frame"]):
                    raise ValueError("Unexpected track confirmation")
                paths[k].append(Point(us, (x + r) / 2, (y + b) / 2, r - x, b - y, count, (x, y, r, b)))
    if (
        count != result["frames"]
        or paths.keys() != tracks.keys()
        or any(
            path[-1].frame != tracks[k]["last_frame"]
            or not any(p.frame == tracks[k]["first_frame"] for p in path)
            for k, path in paths.items()
        )
    ):
        raise ValueError("Incomplete trajectory archive")
    return paths, tracks, trial


def replay(gate, path, first_frame):
    state = None
    events = []
    for p in path:
        state, hits = _advance_validated(
            gate,
            state,
            box=p.box,
            frame_id=p.frame,
            timestamp=ORIGIN + timedelta(microseconds=p.us),
            confirmed=p.frame >= first_frame,
            copy_state=False,
        )
        for hit in hits:
            us = (datetime.fromisoformat(hit["crossed_at"]) - ORIGIN) // timedelta(microseconds=1)
            events.append((us, hit["direction"], hit["frame_before"], hit["frame_after"]))
    return events


def candidates(paths, trial):
    starts = sorted((q[0].us, k) for k, q in paths.items())
    times = [t for t, _ in starts]
    pairs = []
    for a, path in paths.items():
        end = path[-1].us
        tail = endpoint([p[:5] for p in path[-6:]], True)
        if not tail:
            continue
        for _, b in starts[bisect_right(times, end) : bisect_right(times, end + GAP_US)]:
            if motion_match(tail, endpoint([p[:5] for p in paths[b][:6]], False)):
                pairs.append((a, b))
    # Reject alternatives before class filtering. Do not chain joins.
    pairs = unambiguous(pairs)
    uses = Counter(k for pair in pairs for k in pair)
    for a, b in pairs:
        if uses[a] == uses[b] == 1 and len({trial[a]["trial"], trial[b]["trial"]} - {"UNKNOWN"}) <= 1:
            yield a, b


def bridge_windows(paths, gate):
    """Only test a long dropout inside one established aerial track."""

    def side(p):
        return _distance(gate, (p.x, p.box[3]))

    for k, path in paths.items():
        for j in range(6, len(path) - 5):
            a, b = path[j - 1 : j + 1]
            dt = b.us - a.us
            if not 500000 < dt <= 1000000 or side(a) * side(b) > 0:
                continue
            before, after = path[j - 6 : j], path[j : j + 6]
            if any(v.us - u.us > 100000 for block in (before, after) for u, v in zip(block, block[1:])):
                continue
            if max(a.w / b.w, b.w / a.w, a.h / b.h, b.h / a.h) > 1.35:
                continue

            # Both short observed runs must project through the gap, with
            # compatible speed and small lateral drift in vehicle coordinates.
            def consistent(p, q):
                scale = dt / (q.us - p.us)
                dx, dy = (q.x - p.x) * scale, (q.y - p.y) * scale
                return (
                    hypot((b.x - a.x - dx) / a.w, (b.y - a.y - dy) / a.h) < 0.95
                    and (side(q) - side(p)) * (side(b) - side(a)) > 0
                )

            if consistent(before[0], a) and consistent(b, after[-1]):
                yield k, j


def dense_windows(paths, gate):
    """Find short occlusions at a horizontal gate in dense ground views."""
    if gate["start"][1] != gate["end"][1]:
        return
    line = gate["start"][1]
    for k, path in paths.items():
        for j in range(3, len(path) - 2):
            a, b = path[j - 1 : j + 1]
            if not 500000 < b.us - a.us <= 1000000 or (a.box[3] - line) * (b.box[3] - line) >= 0:
                continue
            before, after = path[j - 3 : j], path[j : j + 3]
            if any(q.us - p.us > 200000 for segment in (before, after) for p, q in zip(segment, segment[1:])):
                continue
            delta = b.box[3] - a.box[3]
            if not 0.18 < abs(delta) / a.h < 1.2 or abs(b.x - a.x) > 0.65 * a.w:
                continue
            if max(a.h / b.h, b.h / a.h, a.w / b.w, b.w / a.w) > 1.35:
                continue
            # The bottom edge must keep advancing in both short sequences.
            if (a.box[3] - before[0].box[3]) * delta <= 0 or (after[-1].box[3] - b.box[3]) * delta <= 0:
                continue
            if any(
                abs(p.x - anchor.x) > 0.35 * anchor.w
                for anchor, segment in ((a, before), (b, after))
                for p in segment
            ):
                continue
            yield k, j


def pixels(video, result, paths, pairs, windows):
    """Decode the full source once. Only retain small interior appearance samples."""
    import av
    import cv2

    if digest(video) != result["source_info"]["sha256"]:
        raise ValueError("Wrong video for this recording")
    requests = defaultdict(list)
    for a, b in pairs:
        for p in (paths[a][-1], paths[b][0]):
            requests[p.frame].append(((a, b), p[1:5]))
    for k, j in windows:
        a, b = paths[k][j - 1 : j + 1]
        for fraction in (0, 0.25, 0.5, 0.75, 1):
            frame = round(a.frame + (b.frame - a.frame) * fraction)
            f = (frame - a.frame) / (b.frame - a.frame)
            requests[frame].append(((k, -j), tuple(x + f * (y - x) for x, y in zip(a[1:5], b[1:5]))))
    samples = defaultdict(list)
    count = 0
    with av.open(str(video)) as source:
        stream = source.streams.video[0]
        stream.thread_type = "AUTO"
        for count, frame in enumerate(source.decode(stream), 1):
            w, h = frame.width, frame.height
            if [w, h] != result["source_info"]["dimensions"]:
                raise ValueError("Unexpected video dimensions")
            todo = requests.pop(count, ())
            if not todo:
                continue
            image = frame.to_ndarray(format="bgr24")
            for key, (x, y, width, height) in todo:
                if min(width * w, height * h) < 16:
                    continue
                crop = image[
                    round((y - 0.32 * height) * h) : round((y + 0.32 * height) * h),
                    round((x - 0.32 * width) * w) : round((x + 0.32 * width) * w),
                ]
                samples[key].append(
                    cv2.resize(crop, (10, 10), interpolation=cv2.INTER_AREA).astype("float32")
                )
    if count != result["frames"] or requests:
        raise ValueError("Source video and trace lengths differ")
    return samples


def appearance(samples):
    import numpy as np

    if len(samples) < 2:
        return None
    errors = [float(np.abs(a - b).mean()) for a, b in zip(samples, samples[1:])]
    return (
        round(max(errors), 2),
        round(float(np.abs(samples[0] - samples[-1]).mean()), 2),
        round(min(float(a.std()) for a in samples), 2),
    )


def at(path, us):
    """Approximate geometry for comparison only, never feed it to the counter."""
    j = bisect_left(path, (us,))
    if j < len(path) and path[j].us == us:
        return path[j][1:5]
    if not 0 < j < len(path):
        return None
    a, b = path[j - 1 : j + 1]
    if b.us - a.us > 210000:
        return None
    f = (us - a.us) / (b.us - a.us)
    return tuple(x + (y - x) * f for x, y in zip(a[1:5], b[1:5]))


def same_passage(gate, left, right, ta, tb):
    """Look for sustained overlap of two alternating IDs at the gate.

    Only compare the same instant, never a pair of cars arriving in the same
    lane at separate times. Compare bottom anchors as well as the centres
    because a detector may split the cab off a box truck.
    """
    delta = abs(ta - tb)
    if delta > 800000:
        return False
    start = min(ta, tb) - 400000
    end = max(ta, tb) + 400000
    times = sorted(
        {
            p.us
            for path in (left, right)
            for p in path[bisect_left(path, (start,)) : bisect_right(path, (end,))]
        }
    )
    scores = []
    horizontal = abs(gate["end"][0] - gate["start"][0]) > abs(gate["end"][1] - gate["start"][1])
    for us in times:
        a, b = at(left, us), at(right, us)
        if a is None or b is None:
            continue
        x, y, w, h = a
        X, Y, W, H = b
        offset = hypot((X - x) / max(w, W), (Y - y) / max(h, H))
        scale = max(w / W, W / w, h / H, H / h)
        bottom = hypot((X - x) / max(w, W), (Y + H / 2 - y - h / 2) / max(h, H))
        anchored = (
            horizontal and delta <= 80000 and bottom < 0.09 and max(w / W, W / w) < 1.27 and scale < 1.9
        )
        scores.append((us, offset < 0.125 and scale < 1.32, offset < 0.21 and scale < 1.6, anchored))
    n = len(scores)
    if n < 2:
        return False
    strict = sum(s[1] for s in scores)
    if delta <= 250000:
        return (
            (strict >= 3 and strict >= 0.8 * n)
            or (delta <= 25000 and strict == n)
            or (n >= 5 and sum(s[3] for s in scores) >= 0.85 * n)
        )
    return (
        n >= 10
        and scores[-1][0] - scores[0][0] >= delta
        and strict >= 0.4 * n
        and sum(s[2] for s in scores) >= 0.9 * n
    )


def identity_jump(path, us):
    j = bisect_left(path, (us,))
    if not 0 < j < len(path):
        return False
    a, b = path[j - 1 : j + 1]
    return b.frame - a.frame >= 2 and max(a.h / b.h, b.h / a.h) > 3 and max(a.w / b.w, b.w / a.w) > 1.4


def lateral_jump(path, us):
    """Reject a long cross-lane ID switch only when both observed runs contradict it."""
    j = bisect_left(path, (us,))
    if j < 3 or j + 1 >= len(path):
        return False
    a, b = path[j - 1:j + 1]
    dt = b.us - a.us
    dx, dy = b.x - a.x, b.box[3] - a.box[3]
    if (dt < 200000 or b.frame - a.frame < 4
            or abs(dx) < 1.75 * max(a.w, b.w) or abs(dy) < 0.6 * max(a.h, b.h)
            or max(a.h, b.h) < 1.5 * min(a.h, b.h)):
        return False
    motion = []
    for u, v in ((path[j - 3], a), (b, path[min(j + 2, len(path) - 1)])):
        if v.us - u.us > 150000:
            return False
        factor = dt / (v.us - u.us)
        horizontal = (v.x - u.x) * factor / dx
        vertical = (v.box[3] - u.box[3]) * factor / dy
        # Either run projecting through the gap is enough to retain it.
        if horizontal > 0.5 and vertical > 0.5:
            return False
        motion.append(horizontal)
    return min(motion) <= 0


def alternating_cab(gate, cab, body, ta, tb):
    """Require alternating large-vehicle boxes with one moving ground contact."""
    if gate["start"][1] != gate["end"][1] or abs(ta - tb) > 25000:
        return False
    start, stop = min(ta, tb) - 300000, max(ta, tb) + 300000
    runs = [p[bisect_left(p, (start,)):bisect_left(p, (stop,))] for p in (cab, body)]
    if any(len(run) < 3 for run in runs):
        return False
    if {p.frame for p in runs[0]}.intersection(p.frame for p in runs[1]):
        return False
    # A cab and its load alternate in the detector. Two vehicles passing
    # beside each other can both be visible, or have different bottom edges.
    shared = []
    for t in sorted(p.us for run in runs for p in run):
        a, b = at(cab, t), at(body, t)
        if a is None or b is None:
            continue
        x, y, w, h = a
        X, Y, W, H = b
        if not (1.2 <= W / w <= 2.25 and 1.2 <= H / h <= 2.1
                and abs(X - x) + w / 2 <= 0.54 * W
                and abs(Y + H / 2 - y - h / 2) <= 0.06 * h):
            return False
        shared.append((t, y + h / 2, h))
    return (len(shared) >= 5 and shared[0][0] < min(ta, tb) and shared[-1][0] > max(ta, tb)
            and shared[-1][0] - shared[0][0] >= 100000
            and abs(shared[-1][1] - shared[0][1]) > 0.15 * shared[0][2])


def deduplicate(gate, paths, events):
    """Suppress only the weaker crossing, never all events of a reused ID."""

    def quality(e):
        path = paths[e["track_id"]]
        t = e["elapsed_us"]
        nearby = bisect_left(path, (t + 500000,)) - bisect_left(path, (t - 500000,))
        return (nearby, -(e["frame_after"] - e["frame_before"]), len(path))

    kept = []
    by_second = defaultdict(list)
    rejected = []
    for e in sorted(events, key=quality, reverse=True):
        k = e["track_id"]
        if identity_jump(paths[k], e["elapsed_us"]):
            rejected.append(dict(e, reason="scale_jump"))
            continue
        if gate["start"][0] == gate["end"][0] and lateral_jump(paths[k], e["elapsed_us"]):
            rejected.append(dict(e, reason="lateral_jump"))
            continue
        second = e["elapsed_us"] // 1000000
        nearby = (other for bucket in (second - 1, second, second + 1) for other in by_second.get(bucket, ()))
        for other in nearby:
            m = other["track_id"]
            if (
                m == k
                or other["direction"] != e["direction"]
                or len({other["trial"], e["trial"]} - {"UNKNOWN"}) > 1
            ):
                continue
            if {e["trial"], other["trial"]} in ({"UNKNOWN", "MV"}, {"UNKNOWN", "HV"}):
                truck, unknown = (other, e) if e["trial"] == "UNKNOWN" else (e, other)
                if alternating_cab(gate, paths[truck["track_id"]], paths[unknown["track_id"]],
                                   truck["elapsed_us"], unknown["elapsed_us"]):
                    if other["trial"] == "UNKNOWN":
                        other.update(trial=truck["trial"], class_source_id=truck.get("source_id", k))
                    rejected.append(dict(e, reason="alternating_cab", kept_id=m))
                    break
            if same_passage(gate, paths[k], paths[m], e["elapsed_us"], other["elapsed_us"]):
                # Keep the better timestamp. Retain an existing class only
                # for a nearly simultaneous, independently established duplicate.
                if (
                    other["trial"] == "UNKNOWN"
                    and e["trial"] != "UNKNOWN"
                    and abs(other["elapsed_us"] - e["elapsed_us"]) <= 50000
                    and len(paths[k]) >= 30
                    and e["reason"] == "original"
                ):
                    other.update(trial=e["trial"], class_source_id=e.get("source_id", k))
                rejected.append(dict(e, reason="overlapping_ids", kept_id=m))
                break
        else:
            kept.append(dict(e))
            by_second[second].append(kept[-1])
    return sorted(kept, key=lambda e: e["elapsed_us"]), rejected


def aerial_class(track, a, b):
    if track["trial"] != "UNKNOWN":
        return track["trial"]
    # The long gap can veto an otherwise consistent earlier camera review.
    # Require both overhead and zoomed evidence on multiple real frames.
    views = [v for v in track["views"] if a.us - 1500000 <= v["us"] <= b.us + 1500000 and v["cover"] < 0.2]
    support = set()
    for v in views:
        zoom = v.get("zoom") or {}
        if v.get("aerial_score", 0) > 0.6 and v.get("aerial") != "car":
            return "UNKNOWN"
        if zoom.get("confidence", 0) > 0.6 and zoom.get("category") not in ("car", "van"):
            return "UNKNOWN"
        if (
            v.get("aerial") == "car"
            and v.get("aerial_score", 0) >= 0.6
            and zoom.get("category") == "car"
            and zoom.get("confidence", 0) >= 0.7
            and zoom.get("iou", 0) >= 0.65
        ):
            support.add(v["frame"])
    return "LV" if len(support) >= 2 else "UNKNOWN"


def signature(e):
    return e["elapsed_us"], e["direction"], e["frame_before"], e["frame_after"]


def repair(result, previous, video, trace):
    paths, tracks, trial = load_paths(result, previous, trace)
    gate = counting_line(result["line"])
    original = defaultdict(list)
    for e in previous["events"]:
        original[e["track_id"]].append(signature(e))
    for k, path in paths.items():
        if replay(gate, path, tracks[k]["first_frame"]) != original[k]:
            raise ValueError("Baseline counter did not reproduce archived events")
    pairs = list(candidates(paths, trial))
    aerial = result["profile"]["scene_profile"].startswith("overhead")
    dense = result["profile"]["scene_profile"] == "dense"
    windows = (
        list(bridge_windows(paths, gate)) if aerial else list(dense_windows(paths, gate)) if dense else []
    )
    windows = [(k, j) for k, j in windows if not original[k]]
    samples = pixels(video, result, paths, pairs, windows)
    links = []
    changes = []
    aliases = {}

    def recover(k, hit, label, reason):
        us, dr, fb, fa = hit
        changes.append(
            dict(
                track_id=k,
                elapsed_us=us,
                direction=dr,
                frame_before=fb,
                frame_after=fa,
                trial=label,
                reason=reason,
            )
        )

    for a, b in pairs:
        patches = samples[a, b]
        if len(patches) != 2:
            continue
        error, _, texture = appearance(patches)
        # The generic detector can change its mind between body types.
        # Demand a tighter appearance match if it did.
        limit = 24 if tracks[a]["label"] == tracks[b]["label"] else 18
        if error > limit or texture < 10:
            continue
        merged = paths[a] + paths[b]
        combined = replay(gate, merged, tracks[a]["first_frame"])
        old = original[a] + original[b]
        if any(x not in combined for x in old) or len(combined) > len(old) + 1:
            continue
        extra = [h for h in combined if h not in old]
        if extra:
            if old:
                continue
            labels = {trial[a]["trial"], trial[b]["trial"]}
            recover(a, extra[0], labels.pop() if len(labels) == 1 else "UNKNOWN", "linked_crossing")
        aliases[b] = a
        links.append(
            dict(
                left=a,
                right=b,
                from_frame=paths[a][-1].frame,
                to_frame=paths[b][0].frame,
                start_us=paths[a][-1].us,
                end_us=paths[b][0].us,
                color_error=error,
            )
        )
        paths[a] = merged
    for k, j in windows:
        if k in aliases or k in aliases.values() or original[k] or any(e["track_id"] == k for e in changes):
            continue
        patches = samples[k, -j]
        if len(patches) != 5:
            continue
        error, drift, texture = appearance(patches)
        if error > (26 if aerial else 20) or drift > 32 or texture < 10:
            continue
        path = paths[k]
        a, b = path[j - 1 : j + 1]
        # Apply the longer gate only inside this verified pair of endpoints.
        radius = 6 if aerial else 3
        hits = replay(
            dict(gate, max_gap_seconds=1.0), path[j - radius : j + radius], tracks[k]["first_frame"]
        )
        if len(hits) == 1 and hits[0][2:] == (a.frame, b.frame):
            if aerial:
                recover(k, hits[0], aerial_class(trial[k], a, b), "aerial_gap")
            else:
                recover(k, hits[0], trial[k]["trial"], "dense_gap")
    events = [
        dict(
            e, track_id=aliases.get(e["track_id"], e["track_id"]), source_id=e["track_id"], reason="original"
        )
        for e in previous["events"]
    ] + changes
    kept, rejected = deduplicate(gate, paths, events)
    indexes = Counter()
    for e in kept:
        k = e["track_id"]
        indexes[k] += 1
        e["crossing_index"] = indexes[k]
    return dict(
        policy=POLICY,
        previous_policy=previous["policy"],
        session=previous["session"],
        source=previous["source"],
        trace=result["counter_replay"]["observations_sha256"],
        line=result["line"],
        frames=result["frames"],
        raw_tracks=len(paths),
        paths=len(paths) - len(links),
        links=links,
        events=kept,
        rejected=rejected,
        counts=dict(Counter(e["trial"] for e in kept)),
    )
