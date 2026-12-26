"""Suggest pairs of orphaned observed gate crossings for human review.

The caller supplies just one session and the first or last few observations
of uncomplicated gate fragments. A proposal is still an exception, with
both original track identities and their actual crossing brackets retained.
"""

from bisect import bisect_right
from collections import Counter, defaultdict
from itertools import pairwise
from math import hypot
from operator import itemgetter

from .tmc_geometry import GroundPlane, overlap

# Preserve the tracker's ordinary reacquisition horizon for same-ID and
# sparse tracks. A dense split can be flagged for review slightly later,
# but never extends the continuity limit for automatic movements.
_REVIEW_HORIZON_US = 1_500_000
_DENSE_SPLIT_US = 2_000_000


def _velocity(samples):
    """Average the two positions at each end to reduce detector jitter."""
    a, b, c, d = samples[0], samples[1], samples[-2], samples[-1]
    dt = (c.us - a.us) + (d.us - b.us)
    return tuple((c.point[i] + d.point[i] - a.point[i] - b.point[i]) / dt for i in (0, 1))


def _consistent(left, right, same_track):
    """Compare scale, heading and speed using only observed positions."""
    a, b = left[-1], right[0]
    w, h = a.box[2] - a.box[0], a.box[3] - a.box[1]
    u, v = b.box[2] - b.box[0], b.box[3] - b.box[1]
    if max(w / u, u / w, h / v, v / h) > 1.8:
        return False
    dx, dy = b.point[0] - a.point[0], b.point[1] - a.point[1]
    distance = hypot(dx, dy)
    extent = hypot(dx / min(w, u), dy / min(h, v))
    if b.us - a.us > _REVIEW_HORIZON_US:
        if same_track or extent < 0.15 or extent > 5:
            return False
        # A longer interruption requires dense support on BOTH sides and
        # agreement between measured velocities and the net displacement.
        # This predicts no gate contact and creates no interpolated sample.
        if any(
            len(group) < 8 or any(q.us - p.us > 250_000 for p, q in pairwise(group))
            for group in (left, right)
        ):
            return False
        vx, vy = _velocity(left)
        ux, uy = _velocity(right)
        dt = b.us - a.us
        error = hypot((dx - dt * (vx + ux) / 2) / min(w, u), (dy - dt * (vy + uy) / 2) / min(h, v))
        if error > 0.5:
            return False
        speed = distance / dt
        return all(
            0.5 * speed <= hypot(x, y) <= 1.5 * speed and x * dx + y * dy >= 0.95 * hypot(x, y) * distance
            for x, y in ((vx, vy), (ux, uy))
        )
    if extent > 4:
        return False
    if same_track and extent <= 0.20:
        # A short pause in a queue may leave too little displacement for
        # a heading estimate. Require stable, overlapping boxes throughout.
        return all(
            abs(s.point[0] - a.point[0]) < 0.35 * w
            and abs(s.point[1] - a.point[1]) < 0.35 * h
            and w / 1.8 <= s.box[2] - s.box[0] <= 1.8 * w
            and h / 1.8 <= s.box[3] - s.box[1] <= 1.8 * h
            for group in (left, right)
            for s in group
        )
    if extent < 0.15:
        return False
    speed = distance / (b.us - a.us)
    for x, y in (_velocity(left), _velocity(right)):
        norm = hypot(x, y)
        if not 0.35 * speed <= norm <= 2.0 * speed:
            return False
        if x * dx + y * dy < (0.70 if same_track else 0.85) * norm * distance:
            return False
    return True


def _motion(samples):
    # Keep direction estimates local, including on variable-rate clips.
    return (
        len(samples) >= 4
        and samples[-1].us - samples[0].us <= 1_000_000
        and all(s.confirmed for s in samples)
    )


def _bridge(timeline, entry, exit, left, right, view):
    """Reject intervening gate hits, identity changes or competing traversals.

    A same-ID gap can contain one isolated, confirmed observation. Require
    it to corroborate the motion to a quarter of a box. Never manufacture
    a crossing, position or detection for the ledger.
    """
    points = [left.point]
    for tid in {entry["track_id"], exit["track_id"]}:
        stamps = timeline[tid]
        pos = bisect_right(stamps, entry["entry_us"], key=itemgetter(0))
        while pos < len(stamps) and stamps[pos][0] < exit["exit_us"]:
            stamp, event = stamps[pos]
            pos += 1
            if event["reason"] != "observation_gap" or tid != exit["track_id"]:
                return ()
            if stamp == right.us:
                continue  # Expected marker at the first observation of the exit fragment.
            if tid != entry["track_id"] or len(points) > 1 or not left.us < stamp < right.us:
                return ()
            if len(event["path"]) != 1:
                return ()
            point = event["path"][0]
            if view:
                point = view.point(*point)
            if not point:
                return ()
            fraction = (stamp - left.us) / (right.us - left.us)
            residual = [
                (point[i] - left.point[i] - fraction * (right.point[i] - left.point[i]))
                / min(s.box[i + 2] - s.box[i] for s in (left, right))
                for i in (0, 1)
            ]
            if hypot(*residual) > 0.25:
                return ()
            points.append(point)
    return [*points, right.point]


def annotate(events, plan):
    """Decorate mutually unique orphan pairs in place and return their number.

    Called once per tracker session before assigning clip anchors or event IDs.
    Samples are temporary image evidence. Never serialize them in the ledger.
    """
    entries, exits = [], []
    timeline = defaultdict(list)
    for event in events:
        fragment = event.pop("_fragment", ())
        for key in ("entry_us", "exit_us"):
            if event[key] is not None:
                timeline[event["track_id"]].append((event[key], event))
        if event["kind"] != "exception" or not _motion(fragment):
            continue
        if event["reason"] == "entry_without_exit" and event["exit_us"] is None:
            entries.append((event, fragment))
        elif event["reason"] == "exit_without_entry" and event["entry_us"] is None:
            exits.append((event, fragment))
    if not entries or not exits:
        return 0

    for times in timeline.values():
        times.sort(key=itemgetter(0))
    exits.sort(key=lambda pair: pair[1][0].us)
    starts = [fragment[0].us for _, fragment in exits]
    routes = {
        (r["origin"], r["destination"]): r["id"]
        for r in plan["routes"]
        if not r["blind"] and r["origin"] != r["destination"]
    }
    limit = round(plan["max_travel_seconds"] * 1_000_000)
    view = GroundPlane(plan["perspective"]) if plan["perspective"] else None
    lines = [view.line(g["line"]) if view else g["line"] for g in plan["gates"]]
    inbound, outbound = Counter(), Counter()
    matches = {}
    for i, (entry, left) in enumerate(entries):
        last = left[-1]
        low = bisect_right(starts, last.us)
        high = bisect_right(starts, last.us + _DENSE_SPLIT_US)
        for j in range(low, high):
            exit, right = exits[j]
            first = right[0]
            if entry.get("clipped_gate") and exit.get("clipped_gate"):
                continue
            key = (entry["origin"], exit["destination"])
            if key not in routes or not 0 < exit["exit_us"] - entry["entry_us"] <= limit:
                continue
            if not entry["entry_frame"] <= last.frame < first.frame <= exit["exit_before"]:
                continue
            same = entry["track_id"] == exit["track_id"]
            if not _consistent(left, right, same):
                continue
            points = _bridge(timeline, entry, exit, last, first, view)
            if not points or any(overlap((*a, *b), line) for a, b in pairwise(points) for line in lines):
                continue
            inbound[j] += 1
            outbound[i] += 1
            matches[i] = (j, routes[key], first.us - last.us)

    proposed = 0
    for i, (j, route, gap) in matches.items():
        if inbound[j] != 1 or outbound[i] != 1:
            continue
        entry, left = entries[i]
        exit, right = exits[j]
        same = entry["track_id"] == exit["track_id"]
        entry.update(
            route_id=route,
            recovery={
                "method": "same_track_gap" if same else "split_track",
                "entry_track_id": entry["track_id"],
                "exit_track_id": exit["track_id"],
                "exit_ordinal": exit["ordinal"],
                "gap_us": gap,
                "entry_last_frame": left[-1].frame,
                "exit_first_frame": right[0].frame,
            },
        )
        for name in ("destination", "exit_us", "exit_frame", "exit_before"):
            entry[name] = exit[name]
        exit["recovery_partner"] = {"entry_track_id": entry["track_id"], "entry_ordinal": entry["ordinal"]}
        proposed += 1
    return proposed
