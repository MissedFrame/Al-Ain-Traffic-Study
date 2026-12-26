"""Offline supplemental counts on a horizontal segment, from a separate detector.

The recovered paths use only detector observations. A gap may bracket a crossing
but an extrapolation cannot create one. The original passage ledger stays intact.
"""

from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass, replace
import gzip
import json
from math import hypot, log
from statistics import median

from study_classification import field_gate_detection as detector
from study_classification.uvh26_matching import matching_policy, _label_key
from study_classification.uvh26_detector import ASSETS, CHECKPOINT

POLICY = "field_gate_recovery_v1"
CLASSES = dict(matching_policy()["class_map"], threewheeler="3W", muv="UNKNOWN")


@dataclass(frozen=True)
class Observation:
    frame: int
    us: int
    x: float
    bottom: float
    width: float
    height: float
    label: str
    score: float
    texture: bytes
    screened: bool = False

    def box(self):
        return [self.x - self.width / 2, self.bottom - self.height, self.x + self.width / 2, self.bottom]


def read_frames(result, file, *, vertical=False):
    with gzip.open(file, "rt", encoding="utf8") as stream:
        meta = json.loads(next(stream))
        dims = result["source_info"]["dimensions"]
        expected = dict(
            policy=detector.POLICY,
            source=result["source_info"]["sha256"],
            session=result["session_id"],
            line=result["line"],
            frames=result["frames"],
            dimensions=dims,
            bounds=list(
                detector.region(result["line"], *dims, wide=meta.get("wide", False), vertical=vertical)
            ),
            floor=detector.FLOOR,
            model=ASSETS[CHECKPOINT][1],
        )
        stride = meta["stride"]
        if (
            result["frames"] < 1
            or type(stride) is not int
            or stride < 1
            or any(meta[k] != v for k, v in expected.items())
        ):
            raise ValueError("Different detector, recording, line or session")
        yield meta
        last = -1
        for index, frame in enumerate(range(1, result["frames"] + 1, stride)):
            row = json.loads(stream.readline())
            if not isinstance(row, list) or row[0] != frame or type(row[1]) is not int or row[1] <= last:
                raise ValueError("Missing frame or invalid clock")
            last = row[1]
            yield row
        if (
            json.loads(stream.readline()) != dict(decoded=result["frames"], sampled=index + 1)
            or stream.read()
        ):
            raise ValueError("Incomplete detector pass")


def observations(line, frame, us, rows, *, vertical=False):
    start, y, end, _ = line
    kept = []
    for raw, score, left, t, r, b, texture in sorted(rows, key=lambda q: -q[1]):
        if not (0 <= left < r <= 1 and 0 <= t < b <= 1 and 0 < score <= 1 and len(texture) == 96):
            raise ValueError("Invalid vehicle observation")
        x = (left + r) * 0.5
        label = CLASSES.get(_label_key(raw))
        if label is None or score < 0.27:
            continue
        if not vertical and (b < y - 0.265 or not start - 0.22 <= x <= end + 0.22):
            continue
        # Remove duplicate query boxes before association. Adjacent riders often overlap.
        if any(
            abs(x - a.x) < 0.25 * min(a.width, r - left)
            and abs(b - a.bottom) < 0.19 * min(a.height, b - t)
            and 0.60 < a.width / (r - left) < 1.67
            and 0.60 < a.height / (b - t) < 1.67
            for a in kept
        ):
            continue
        kept.append(Observation(frame, us, x, b, r - left, b - t, label, score, bytes.fromhex(texture)))
    # A rider behind a taller vehicle can lose the bottom half of the box.
    # Keep the observed position. Reduce the weight on appearance and height.
    for i, p in enumerate(kept):
        if p.label == "MC" and any(
            q.label != "MC"
            and q.score > 0.60
            and abs(p.x - q.x) < 0.55 * q.width
            and q.bottom - q.height - 0.018 < p.bottom < q.bottom - 0.025
            for q in kept
        ):
            kept[i] = replace(p, screened=True)
    return kept


def distance(path, b, fast):
    a = path[-1]
    if (a.label == "MC") != (b.label == "MC"):
        return None
    gap = (b.us - a.us) / 1e6
    dx = b.x - a.x
    dy = b.bottom - a.bottom
    w = (a.width + b.width) * 0.5
    h = (a.height + b.height) * 0.5
    screened = a.screened or b.screened
    if fast:
        if b.frame != a.frame + 1 or abs(dx) > 0.265 or abs(dy) > 0.19:
            return None
        # Perspective change is substantial within a single time-lapse step.
        dw = log(b.width / a.width) - 2.8 * dy
        dh = log(b.height / a.height) - 2.3 * dy
        if len(path) == 1 and hypot(dx, dy) > 0.18:
            return None
        if abs(dw) > 0.67 or abs(dh) > (0.78 if screened else 0.49):
            return None
        motion = hypot(dx / 0.17, dy / 0.115)
        size = abs(dw) + abs(dh) * (0.65 if screened else 1.4)
    else:
        if gap > 0.65 or abs(dx) > 0.012 + 0.14 * gap or abs(dy) > 0.018 + 0.47 * gap:
            return None
        dw = log(b.width / a.width)
        dh = log(b.height / a.height)
        if abs(dw) > 0.7 or abs(dh) > (0.84 if screened else 0.72):
            return None
        # A partly hidden rider's head can stay in view when the wheels disappear.
        # Use the top edge for association only if the change fits the same narrow body.
        follow_top = (
            screened
            and abs(dh) > 0.2
            and abs(dw) < 0.4
            and abs(dx) < 0.45 * w
            and abs(dy - (b.height - a.height)) < 0.018
            and gap <= 0.25
        )
        vertical = dy - (b.height - a.height) if follow_top else dy
        motion = hypot(dx / (0.5 * w + 0.01), vertical / (0.42 * h + 0.01))
        size = abs(dw) + abs(dh) * (0.45 if follow_top else 1.0)
    if len(path) > 1:
        prev = path[-2] if fast else path[max(0, len(path) - 4)]
        dt = min(2.0, (b.us - a.us) / (a.us - prev.us))
        if fast:
            # A reversal with no intermediate stop is usually a following rider.
            if (a.bottom - prev.bottom) * dy < -0.0015 and (a.x - prev.x) * dx < 0:
                return None
            dt *= max(0.7, min(1.45, 1 + 5 * (a.bottom - prev.bottom)))
        ex = dx - (a.x - prev.x) * dt
        ey = dy - (a.bottom - prev.bottom) * dt
        if fast:
            residual = hypot(ex / 0.09, ey / 0.071)
            if hypot(a.x - prev.x, a.bottom - prev.bottom) > 0.028:
                motion = 0.14 * motion + 0.86 * residual
            elif hypot(dx, dy) > 0.065:
                motion += 0.65
        else:
            if follow_top:
                ey = vertical - ((a.bottom - a.height) - (prev.bottom - prev.height)) * dt
            motion = 0.25 * motion + 0.75 * hypot(ex / (0.44 * w + 0.008), ey / (0.25 * h + 0.01))
    color = sum(abs(i - j) for i, j in zip(a.texture, b.texture)) / len(a.texture)
    if screened and len(path) >= 3 and a.score > 0.54 and b.score > 0.54:
        color *= 0.7
    mismatch = 0.34 if a.label != b.label else 0.0
    if fast:
        return motion + 1.25 * size + color / 43 + mismatch + 0.38 * (1 - b.score)
    return motion + 0.74 * size + color / 52 + mismatch + 0.38 * (1 - b.score) + gap * 0.85


def assignment(left, right, cost, limit):
    import numpy as np
    from scipy.optimize import linear_sum_assignment

    if not left or not right:
        return []
    mat = np.full((len(left), len(right) + len(left)), limit, dtype=float)
    for i, a in enumerate(left):
        for k, b in enumerate(right):
            value = cost(a, b)
            if value is not None and value < limit:
                mat[i, k] = value
    return [
        (int(i), int(k)) for i, k in zip(*linear_sum_assignment(mat)) if k < len(right) and mat[i, k] < limit
    ]


def trajectories(line, frames, fast):
    live = []
    for frame, us, rows in frames:
        current = observations(line, frame, us, rows)
        active = []
        for path in live:
            if frame - path[-1].frame > 1 if fast else us - path[-1].us > 650000:
                yield path
            else:
                active.append(path)
        pairs = assignment(active, current, lambda a, b: distance(a, b, fast), 3.15 if fast else 2.0)
        for i, k in pairs:
            active[i].append(current[k])
        matched = {k for _, k in pairs}
        live = active + [
            [p]
            for k, p in enumerate(current)
            if k not in matched and p.score >= (0.35 if p.screened and not fast else 0.44)
        ]
    yield from live


def vote(points, fast):
    weights = Counter()
    for p in points:
        weights[p.label] += p.score**2
    top = weights.most_common(1)[0][0]
    votes = sum(p.label == top and p.score >= 0.54 for p in points)
    agreement = weights[top] / sum(weights.values())
    return top if votes >= (2 if fast else 3) and agreement >= 0.67 else "UNKNOWN"


@dataclass
class Crossing:
    us: int
    x: float
    width: float
    a: Observation
    b: Observation
    label: str
    points: list

    @property
    def direction(self):
        return "negative_to_positive" if self.b.bottom > self.a.bottom else "positive_to_negative"


def crossing(line, path, fast):
    left, y, right, _ = line
    if len(path) < (2 if fast else 4):
        return
    for j, (a, b) in enumerate(zip(path, path[1:]), 1):
        if (a.bottom < y) == (b.bottom < y) or b.us - a.us > 450000:
            continue
        f = (y - a.bottom) / (b.bottom - a.bottom)
        x = a.x + f * (b.x - a.x)
        if not left <= x <= right:
            continue
        pos = 1 if b.bottom > a.bottom else -1
        pts = path[max(0, j - 6) : j + 6]
        if fast:
            if a.label == "MC" and max(a.score, b.score) < 0.74 and sum(p.score >= 0.8 for p in pts) < 2:
                continue
            firm = sum(p.score >= 0.65 for p in pts)
            if (
                min(a.score, b.score) < 0.4
                or abs(b.bottom - a.bottom) < 0.012
                or (max(a.score, b.score) < 0.74 and firm < 3)
                or (
                    len(pts) == 2
                    and (min(a.score, b.score) < 0.62 or hypot(a.x - b.x, a.bottom - b.bottom) > 0.18)
                )
            ):
                continue
        else:
            if j < 2 or len(path) - j < 2 or sum(p.score > 0.55 for p in pts) < 3:
                continue
            clearance = max(0.008, 0.07 * min(a.height, b.height))
            # Let a slowly advancing queue clear the line. Require the median
            # on both sides and at least two agreeing observations each way.
            before = [(y - p.bottom) * pos for p in path[max(0, j - 40) : j] if a.us - p.us <= 4000000]
            after = [(p.bottom - y) * pos for p in path[j : j + 40] if p.us - b.us <= 4000000]
            if any(
                len(group) < 2 or median(group) < clearance or sum(v > 0 for v in group) < 2
                for group in (before, after)
            ):
                continue
        return Crossing(
            round(a.us + f * (b.us - a.us)), x, (a.width + b.width) / 2, a, b, vote(pts, fast), pts
        )


def anchor(event, path):
    us = event["elapsed_us"]
    idx = bisect_left(path, (us,))
    if not 0 < idx < len(path):
        raise ValueError("Existing crossing outside original path")
    a, b = path[idx - 1 : idx + 1]
    f = (us - a.us) / (b.us - a.us)
    return (us, a.x + f * (b.x - a.x), a.w + f * (b.w - a.w), event["direction"], path)


def overlap(anchor, hit):
    """Compare measured positions at the same frames across both trackers."""
    path = anchor[-1]
    shared = 0
    for p in hit.points:
        i = bisect_left(path, (p.us,))
        if i == len(path) or path[i].us != p.us:
            continue
        q = path[i]
        if (
            0.45 < p.width / q.w < 2.2
            and abs(p.x - q.x) < 0.38 * max(q.w, p.width)
            and abs(p.bottom - q.box[-1]) < 0.27 * max(q.h, p.height)
        ):
            shared += 1
    return shared


def match_cost(spot, hit, fast):
    us, x, w, dr, _ = spot
    dt = abs(us - hit.us) / 1e6
    dx = abs(x - hit.x)
    if dt > (0.15 if fast else 1.2) or dx > (0.17 if fast else 0.09):
        return None
    shared = overlap(spot, hit)
    limit = (0.035 if fast else 0.008) + 0.55 * min(w, hit.width)
    if shared < 2 and (dt > (0.087 if fast else 0.56) or dx > limit or (dr != hit.direction and dt > 0.15)):
        return None
    return (
        dx / limit
        + dt / (0.06 if fast else 0.5)
        + 0.4 * (dr != hit.direction)
        + 0.35 * abs(log(w / hit.width))
        - 0.5 * min(4, shared)
    )


def approach_direction(result, previous, control, trace, *, elevated=False):
    """Enable a tighter detector crop for distant, predominantly one-way traffic."""
    from study_classification.field_continuity import at, load_paths

    left, y, right, bottom = result["line"]
    events = control["events"]
    if y != bottom or left >= right or not 0 < y < 1 or len(events) < 8:
        return None
    direction, count = Counter(e["direction"] for e in events).most_common(1)[0]
    if count < 0.85 * len(events):
        return None
    paths, _, _ = load_paths(result, previous, trace)
    # Estimate scale at the line, before a vehicle fills the foreground.
    sizes = [box[2:] for e in events if e["reason"] == "original"
             and (box := at(paths[e.get("source_id", e["track_id"])], e["elapsed_us"]))]
    if len(sizes) < 8:
        return None
    if elevated:
        # Only switch away from the road-view detector for small, wide roof views.
        if (median(h for _, h in sizes) <= 0.06
                and median(w / h for w, h in sizes) >= 1.2
                and sum(e["trial"] == "LV" for e in events) > len(events) / 2):
            return direction
    elif median(w for w, _ in sizes) <= 0.10 and median(h for _, h in sizes) <= 0.12:
        return direction
    return None


def supported_approach(hit, direction):
    """Require a sustained class vote and actual movement across the segment."""
    if hit.direction != direction or hit.label == "UNKNOWN":
        return False
    strong = [p for p in hit.points if p.score >= 0.65 and p.label == hit.label]
    return (len(strong) >= 4 and strong[-1].us - strong[0].us >= 200000
            and strong[0].us < hit.us < strong[-1].us
            and not any(p.score >= 0.7 and p.label not in (hit.label, "UNKNOWN") for p in hit.points))


def fuse(control, paths, hits, fast, *, protected=()):
    original = [dict(e) for e in control["events"]]
    spots = [anchor(e, paths[e["track_id"]]) for e in original]
    hits = sorted(hits, key=lambda e: e.us)
    pairs = assignment(spots, hits, lambda a, b: match_cost(a, b, fast), 2.8)
    matched = {k: i for i, k in pairs}
    multiplicity = Counter(e["track_id"] for e in original)
    audit = []
    added = []
    next_id = max(paths, default=0) + 1
    for k, hit in enumerate(hits):
        record = dict(
            elapsed_us=hit.us,
            x=hit.x,
            width=hit.width,
            direction=hit.direction,
            label=hit.label,
            frame_before=hit.a.frame,
            frame_after=hit.b.frame,
            screened_frames=[p.frame for p in hit.points if p.screened],
            support=[[p.frame, p.score, p.label, *[round(q, 6) for q in p.box()]] for p in hit.points],
        )
        audit.append(record)
        if k in matched:
            i = matched[k]
            old = original[i]
            shared = overlap(spots[i], hit)
            record.update(action="confirmed", track_id=old["track_id"], shared=shared)
            if (
                old["trial"] == "UNKNOWN"
                and multiplicity[old["track_id"]] == 1
                and old["track_id"] not in protected
                and hit.label != "UNKNOWN"
                and shared >= 3
                and old["direction"] == hit.direction
                and sum(p.label == hit.label and p.score >= 0.72 for p in hit.points) >= 3
                and all(p.label == hit.label or p.score < 0.60 for p in (hit.a, hit.b))
                and sum(p.label == hit.label for p in hit.points) >= 0.8 * len(hit.points)
            ):
                old.update(pre_gate=old["trial"], trial=hit.label)
                record.update(action="classified")
            continue
        # A second fragment can also touch the primary path. Count it only if
        # it has independent spatial evidence at the gate.
        other = next(
            (
                i
                for i, sp in enumerate(spots)
                if abs(sp[0] - hit.us) < (120000 if fast else 1200000)
                and abs(sp[1] - hit.x) < 0.8 * max(sp[2], hit.width)
                and overlap(sp, hit) >= 3
                and (not fast or abs(sp[0] - hit.us) < 45000)
            ),
            None,
        )
        if other is not None:
            record.update(action="overlap", track_id=original[other]["track_id"])
            continue
        record.update(action="added", track_id=next_id)
        added.append(
            dict(
                track_id=next_id,
                elapsed_us=hit.us,
                frame_before=hit.a.frame,
                frame_after=hit.b.frame,
                direction=hit.direction,
                trial=hit.label,
                crossing_index=1,
                reason="gate_recovery",
            )
        )
        next_id += 1
    events = sorted(original + added, key=lambda e: (e["elapsed_us"], e["track_id"]))
    return dict(
        control,
        policy=POLICY,
        previous_policy=control["policy"],
        fast=fast,
        gate_paths=len(added),
        events=events,
        counts=dict(Counter(e["trial"] for e in events)),
        evidence=audit,
        gate_counts=dict(Counter(e["action"] for e in audit)),
    )


def combined(frames, wide_frames, meta):
    # Use the wider view where the tighter crop clips a vehicle. Interior
    # proposals from either scale compete in the same duplicate filter.
    left, _, r, _ = meta["bounds"]
    width = meta["dimensions"][0]
    for (n, us, rows), (n2, us2, extra) in zip(frames, wide_frames, strict=True):
        if (n, us) != (n2, us2):
            raise ValueError("Inconsistent supplemental frame clock")
        primary = [row for row in rows if row[2] * width > left + 4 and row[4] * width < r - 4]
        yield n, us, primary + [row for row in extra if row[1] >= 0.50]


def synchronized(frames, trace):
    with gzip.open(trace, "rt") as source:
        clock = enumerate(source, 1)
        for row in frames:
            for n, raw in clock:
                if n == row[0]:
                    if json.loads(raw)[0] != row[1]:
                        raise ValueError("Detector time differs from replay")
                    yield row
                    break
            else:
                raise ValueError("Detector runs beyond the tracker trace")


def review(result, previous, control, trace, file, *, fast=False, wide_file=None, approach=None):
    from study_classification import field_continuity

    if (
        control["policy"] != field_continuity.POLICY
        or control["source"] != result["source_info"]["sha256"]
        or control["session"] != result["session_id"]
        or control["line"] != result["line"]
        or control["frames"] != result["frames"]
        or control["trace"] != result["counter_replay"]["observations_sha256"]
    ):
        raise ValueError("Different continuity pass")
    paths, _, _ = field_continuity.load_paths(result, previous, trace)
    for link in control["links"]:
        paths[link["left"]] += paths[link["right"]]
    frames = read_frames(result, file)
    meta = next(frames)
    if fast and meta["stride"] != 1:
        raise ValueError("Time lapse requires consecutive frames")
    if wide_file is not None:
        extra = read_frames(result, wide_file)
        wide_meta = next(extra)
        if meta.get("wide") or not wide_meta.get("wide") or wide_meta["stride"] != meta["stride"]:
            raise ValueError("Expected matching narrow and wide detector passes")
        frames = combined(frames, extra, meta)
        meta["supplemental"] = wide_meta
    line = result["line"]
    hits = [
        e
        for path in trajectories(line, synchronized(frames, trace), fast)
        if (e := crossing(line, path, fast))
    ]
    protected = set()
    if approach is not None:
        hits = [hit for hit in hits if supported_approach(hit, approach)]
        # Avoid overriding a repeated independent truck/bus determination
        # with a passenger vote on a head-on pickup or panel van.
        for track in previous["tracks"]:
            views = track.get("passage_check", {}).get("views", ())
            if sum(1 for v in views if (m := v.get("local")) and m["raw"] in ("truck", "bus")
                   and m["confidence"] >= 0.55 and m["overlap"] >= 0.5) >= 3:
                protected.add(track["track"])
    return dict(fuse(control, paths, hits, fast, protected=protected), detector=meta)
