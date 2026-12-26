"""Read-only TMC replay on one continuous, already analyzed camera session.

The caller pins source, view, session, clock and reviewed classifications. Stream
the *observed* boxes of all adjacent parts to a single recount. Crossing times
are relative to the original session. No detector, video or DB dependencies.
"""

from collections import Counter, OrderedDict, deque
from datetime import datetime, timedelta, timezone
from itertools import groupby, pairwise
from math import hypot
from typing import NamedTuple

from .field_movements import _name, counting_line
from .tmc_recovery import annotate
from .passage_engine import _EPS, _advance_validated, _discontinuous_return, _distance, _intersection
from .tmc_geometry import GroundPlane, Suggestions, mark_dividers, overlap, shift


EPOCH = datetime(2000, 1, 1, tzinfo=timezone.utc)
MICROSECOND = timedelta(microseconds=1)
MAX_GAP = 500_000
MAX_SAFE = (1 << 53) - 1


def _label(value):
    if not isinstance(value, str) or not value.isprintable() or not 1 <= len(value.strip()) <= 64:
        raise ValueError("Arm and movement labels require 1 to 64 printable characters")
    return value.strip()


def validate_plan(plan):
    """Normalize a detached revision. Legacy field plans can omit desktop metadata."""
    if not isinstance(plan, dict) or plan.keys() - {
        "kind",
        "gates",
        "routes",
        "max_travel_seconds",
        "perspective",
        "clock_offset_ms",
        "clock_verified",
    }:
        raise ValueError("Unexpected TMC plan fields")
    offset, verified = plan.get("clock_offset_ms", 0), plan.get("clock_verified", False)
    if type(offset) is not int or abs(offset) > 86_400_000 or type(verified) is not bool:
        raise ValueError("Supply a verified clock flag and an integer correction within one day")
    view = GroundPlane(plan["perspective"]) if plan.get("perspective") is not None else None
    gates, routes = plan.get("gates"), plan.get("routes")
    if plan.get("kind") not in ("turning", "weaving"):
        raise ValueError("Select turning or weaving")
    if not isinstance(gates, list) or len(gates) < 2:
        raise ValueError("Configure at least 2 TMC gates")
    if not isinstance(routes, list) or not routes or len(routes) > len(gates) ** 2:
        raise ValueError("Configure unique permitted routes")
    # A saved-track recount is independent of live recorder geometry limits.
    normalized, allowed, ids = [], [], set()
    roles, names, pairs = {}, set(), set()
    for gate in gates:
        if not isinstance(gate, dict) or gate.keys() - {"name", "arm", "line", "role", "enter_direction"}:
            raise ValueError("Unexpected TMC gate fields")
        name = _name(gate.get("name"))
        if name.casefold() in names or gate.get("role", "both") not in ("entry", "exit", "both"):
            raise ValueError("Use unique gate names and valid roles")
        if gate.get("enter_direction") not in ("positive_to_negative", "negative_to_positive"):
            raise ValueError("Specify an entry direction")
        names.add(name.casefold())
        roles[name] = gate.get("role", "both")
        definition = counting_line(gate.get("line"))
        if definition is None:
            raise ValueError("Gate line required")
        line = definition["start"] + definition["end"]
        if any(overlap(prev["line"], line) for prev in normalized):
            raise ValueError("TMC gates must not touch or overlap")
        if view:
            counting_line(view.line(line))
        normalized.append(
            dict(
                name=name,
                line=line,
                arm=_label(gate.get("arm", name)),
                enter_direction=gate.get("enter_direction"),
                role=gate.get("role", "both"),
            )
        )
    for i, route in enumerate(routes, 1):
        if not isinstance(route, dict) or route.keys() - {"id", "origin", "destination", "turn", "blind"}:
            raise ValueError("Unexpected TMC route fields")
        key = _name(route.get("id", f"R{i:03}"))
        if key.casefold() in ids or type(route.get("blind", False)) is not bool:
            raise ValueError("Use unique route identifiers and a boolean blind flag")
        ids.add(key.casefold())
        origin, destination = _name(route.get("origin")), _name(route.get("destination"))
        if (
            (origin, destination) in pairs
            or roles.get(origin) not in ("entry", "both")
            or roles.get(destination) not in ("exit", "both")
        ):
            raise ValueError("Unknown, duplicate or impossible movement route")
        pairs.add((origin, destination))
        allowed.append(
            dict(
                id=key,
                origin=origin,
                destination=destination,
                turn=_label(route.get("turn")),
                blind=route.get("blind", False),
            )
        )
    maximum = plan.get("max_travel_seconds", 120)
    if type(maximum) not in (int, float) or not 0.1 <= maximum <= 86400:
        raise ValueError("Use a travel time between 0.1 seconds and a day")
    return dict(
        kind=plan["kind"],
        gates=normalized,
        routes=allowed,
        max_travel_seconds=float(maximum),
        perspective=view.corners if view else None,
        clock_offset_ms=offset,
        clock_verified=verified,
    )


def _checked(observations):
    last_time = last_frame = -1
    seen = set()
    for frame, elapsed, tid, box, confirmed in observations:
        if (
            type(frame) is not int
            or not 0 <= frame <= MAX_SAFE
            or type(elapsed) is not int
            or not 0 <= elapsed <= MAX_SAFE
            or type(tid) is not int
            or not 1 <= tid <= MAX_SAFE
            or type(confirmed) is not bool
        ):
            raise ValueError("Invalid TMC observation metadata")
        if frame != last_frame:
            if frame < last_frame or elapsed <= last_time:
                raise ValueError("TMC requires strictly ordered frame and elapsed clocks")
            last_time, last_frame = elapsed, frame
            seen.clear()
        if tid in seen or elapsed != last_time:
            raise ValueError("Repeated track or inconsistent time in one TMC frame")
        seen.add(tid)
        if (
            not isinstance(box, (list, tuple))
            or len(box) != 4
            or not all(type(v) in (int, float) and 0 <= v <= 1 for v in box)
            or box[0] >= box[2]
            or box[1] >= box[3]
        ):
            raise ValueError("TMC requires a normalized observed box")
        yield frame, elapsed, tid, box, confirmed


def _aligned_gap(samples):
    """Require measured motion before and after a separated pair of boxes.

    A fast vehicle can move its whole length through a gate during a short
    occlusion. Compare the velocities across the gap and the two adjacent
    observed steps on each side. Never create a position or merge IDs.
    """

    def velocity(a, b):
        dt = b[1] - a[1]
        return ((b[2] - a[2]) / dt, (b[3] - a[3]) / dt)

    a, _, b, c, _, d = samples
    if b[1] - a[1] > 150_000 or d[1] - c[1] > 150_000:
        return False
    vx, vy = velocity(b, c)
    gap2 = vx * vx + vy * vy
    if not gap2:
        return False
    for x, y in (velocity(a, b), velocity(c, d)):
        speed2 = x * x + y * y
        dot = x * vx + y * vy
        if not 0.25**2 * gap2 <= speed2 <= 2.5**2 * gap2:
            return False
        if dot <= 0 or dot * dot < 0.9**2 * gap2 * speed2:
            return False
    return True


class _Path:
    """Keep a sample of actual image anchors, including endpoints, for review."""

    def __init__(self):
        self.points = []
        self.confirmed = False
        self.last_time = -1
        self.previous = None
        self.breaks = []
        self.recent = deque(maxlen=6)

    def add(self, frame, elapsed, box, confirmed):
        if self.previous:
            prev_frame, prev_box = self.previous
            missing = frame - prev_frame - 1
            delay = elapsed - self.last_time
            l, t, r, b = box
            x, y, u, v = prev_box
            area, prior = (r - l) * (b - t), (u - x) * (v - y)
            hole = missing >= 3 and delay >= 150_000
            jump = delay <= 100_000 and max(area, prior) >= 1.8 * min(area, prior)
            if hole or jump:
                intersection = max(0, min(r, u) - max(l, x)) * max(0, min(b, v) - max(t, y))
                weak = intersection < 0.05 * (area + prior - intersection)
                if hole or weak:
                    self.breaks.append((frame, missing if hole else 0, weak))
        self.recent.append((frame, elapsed, (box[0] + box[2]) / 2, box[3]))
        if self.breaks and len(self.recent) == 6:
            gate_frame, missing, weak = self.breaks[-1]
            if missing and weak and gate_frame == self.recent[3][0] and _aligned_gap(self.recent):
                self.breaks[-1] = (gate_frame, missing, False)
        self.previous = frame, tuple(box)
        self.last_time = elapsed
        self.confirmed |= confirmed
        if len(self.points) >= 192:
            # Reduce long queues without retaining boxes for the entire shift.
            self.points = self.points[::2]
        self.points.append((frame, (box[0] + box[2]) / 2, box[3]))

    def check_identity(self, event):
        """Quarantine compound discontinuities without discarding either gate.

        A track ID can survive a handoff to an adjacent vehicle. A gate
        bracket with almost no box overlap needs either missing observations
        or an abrupt scale change to trigger review. Within the trip, require
        multiple extended holes with either a disjoint reacquisition or
        so little coverage that even overlapping endpoints cannot prove ID.
        """
        if event["kind"] != "movement" or not self.breaks:
            return
        start, end = event["entry_before"], event["exit_frame"]
        holes = lost = 0
        disjoint = False
        for frame, missing, weak in self.breaks:
            if not start < frame <= end:
                continue
            if weak and frame in (event["entry_frame"], end):
                event.update(kind="exception", reason="possible_identity_jump_at_gate")
                return
            if missing:
                holes += 1
                lost += missing
                disjoint |= weak
        span = end - start + 1
        if (disjoint and holes >= 2 and 3 * lost >= span) or (holes >= 3 and 2 * lost >= span):
            event.update(kind="exception", reason="fragmented_traversal")

    def trace(self, event):
        points = self.points
        if event["entry_before"] is not None and event["exit_frame"] is not None:
            start, end = event["entry_before"], event["exit_frame"]
            segment = [p for p in points if start - 3 <= p[0] <= end + 3]
            if len(segment) >= 2:
                points = segment
        if len(points) > 32:
            points = [points[round(i * (len(points) - 1) / 31)] for i in range(32)]
        return [[round(x, 6), round(y, 6)] for _, x, y in points]


def _event(reason, entry=None, exit=None, route=None):
    # Exceptions retain the actual available brackets. A competing second
    # entry used as an evidence endpoint never implies an accepted exit.
    result = dict(
        kind="exception" if reason else "movement",
        reason=reason,
        route_id=route and route["id"],
        origin=entry and entry["gate"],
        destination=exit and exit["gate"],
        entry_us=entry and entry["us"],
        exit_us=exit and exit["us"],
        entry_frame=entry and entry["frame_after"],
        exit_frame=exit and exit["frame_after"],
        entry_before=entry and entry["frame_before"],
        exit_before=exit and exit["frame_before"],
        unstable=False,
    )
    if not reason:
        for role, hit in (("entry", entry), ("exit", exit)):
            if hit and hit.get("box") is not None:
                result[role + "_box"] = list(hit["box"])
            if hit and hit.get("crossing") is not None:
                result[role + "_crossing"] = hit["crossing"]
    return result


def _marker(reason, frame, us):
    return _event(reason, dict(gate=None, us=us, frame_before=frame, frame_after=frame))


def _signature(hit):
    return hit["gate"], hit["direction"], hit["frame_before"], hit["frame_after"]


def _pair(hits, cleared, routes, limit):
    """Resolve in crossing time, not the order delayed confirmations arrived."""
    entry = None
    for us, grouped in groupby(sorted(hits, key=lambda h: h["us"]), key=lambda h: h["us"]):
        group = list(grouped)
        hit = group[0]
        if entry and us - entry["us"] > limit:
            yield _event("expired", entry)
            entry = None
        if len(group) > 1 or not hit["allowed"]:
            reason = "competing_hits" if len(group) > 1 else "wrong_direction"
            yield _event(reason, entry, hit)
            entry = None
        elif hit["role"] == "entry":
            if entry:
                yield _event("competing_entries", entry, hit)
                entry = None
            else:
                entry = hit
        elif entry is None:
            yield _event("exit_without_entry", exit=hit)
        else:
            pair = entry["gate"], hit["gate"]
            route = routes.get(pair)
            reason = ""
            if not route:
                reason = "unmapped"
            elif route["blind"]:
                reason = "blind_route"
            elif pair[0] == pair[1] and not {_signature(entry), _signature(hit)} <= cleared:
                reason = "return_clearance_unverified"
            yield _event(reason, entry, hit, route)
            entry = None
    if entry:
        yield _event("entry_without_exit", entry)


def _lines(plan, view, delta):
    returns = {r["origin"] for r in plan["routes"] if r["origin"] == r["destination"]}
    result = []
    for gate in plan["gates"]:
        points = view.line(gate["line"]) if view else gate["line"]
        if delta:
            points = shift(dict(gate, line=points), delta)
        special = gate["name"] in returns
        result.append(
            (
                gate,
                counting_line(points, allow_short_returns=special),
                counting_line(points) if special else None,
            )
        )
    return result


class _Sample(NamedTuple):
    frame: int
    us: int
    point: tuple
    box: tuple
    confirmed: bool


def _attach_bracket(hit, line, before, after):
    """Attach the measured post-gate box and finite-line contact independently of confirmation time."""
    hit["box"] = after.box
    fraction = _intersection(line, before.point, after.point)
    if fraction is not None:
        hit["crossing"] = [a + fraction * (b - a) for a, b in zip(before.point, after.point)]
    return hit


def _coherent_endpoint(samples, through, tail):
    """Require identity and consistent image motion at a truncated track boundary.

    A fast vehicle can enter the view with only one observation outside
    the band. A distant vehicle can have three or more approach samples
    touching the band without arming the full gate. In both cases require
    five confirmed, overlapping observations and measurable forward motion
    with similar heading and speed on either side of the crossing.
    """
    if tail < 4 or tail < through + 2 or through == 2:
        return False
    support = samples[: tail + 1]
    if not all(s.confirmed for s in support):
        return False
    for a, b in pairwise(support):
        l, t, r, v = a.box
        x, y, u, w = b.box
        overlap = max(0, min(r, u) - max(l, x)) * max(0, min(v, w) - max(t, y))
        if overlap < 0.35 * ((r - l) * (v - t) + (u - x) * (w - y) - overlap):
            return False

    def velocity(a, b):
        dt = abs(a.us - b.us)
        return ((b.point[0] - a.point[0]) / dt, (b.point[1] - a.point[1]) / dt)

    x, y = velocity(samples[0], samples[through])
    u, v = velocity(samples[through], samples[tail])
    first, second = hypot(x, y), hypot(u, v)
    return 0.4 * first <= second <= 2.5 * first and x * u + y * v >= 0.85 * first * second


def _endpoint_crossing(gate, line, samples, role, *, corroborated=True):
    """Recover a measured crossing at a truncated approach or departure.

    Read an exit backwards, so both cases move along the entry normal.
    Normally require an armed first sample followed by another observation
    inside the near band. Use the additional motion test only with a fully
    confirmed opposite gate on this track. In all cases require monotone
    progress, two stable far-side samples and at most 500 ms of support.
    """
    if len(samples) < 4:
        return None
    sign = 1 if gate["enter_direction"] == "negative_to_positive" else -1
    band = line["deadband"] + _EPS
    distance = sign * _distance(line, samples[0].point)
    ordinary = distance < -band and -band <= sign * _distance(line, samples[1].point) < -_EPS
    if not ordinary and (not corroborated or distance >= -0.75 * band):
        return None
    first = distance
    bracket = None
    for i, (prev, cur) in enumerate(pairwise(samples), 1):
        current = sign * _distance(line, cur.point)
        if current <= distance + _EPS or abs(current) <= _EPS or abs(cur.us - samples[0].us) > MAX_GAP:
            return None
        l, t, r, b = prev.box
        x, y, u, v = cur.box
        if min(r, u) <= max(l, x) or min(b, v) <= max(t, y):
            return None
        if distance < 0 < current:
            # A lone near-side measurement must clear the band by 50%.
            if i == 1 and first >= -1.5 * band:
                return None
            bracket = i
        if bracket and distance > band and (ordinary or i >= max(4, bracket + 2)):
            if not ordinary and not _coherent_endpoint(samples, bracket, i):
                return None
            before, after = samples[bracket - 1], samples[bracket]
            if role == "exit":
                before, after = after, before
            fraction = _intersection(line, before.point, after.point)
            if fraction is None:
                return None
            hit = dict(
                gate=gate["name"],
                frame_before=before.frame,
                frame_after=after.frame,
                us=before.us + round((after.us - before.us) * fraction),
            )
            return _attach_bracket(hit, line, before, after)
        distance = current
    return None


class _Matcher:
    """One track, one gate placement, only within its current continuity interval."""

    def __init__(self, lines, routes, limit, quality):
        self.lines, self.routes, self.limit = lines, routes, limit
        self.quality = quality
        self.states, self.protected = {}, {}
        self.hits, self.cleared, self.events = [], set(), []
        # Bound each endpoint independently of the lifetime of a queueing
        # track. 32 samples cover the 500 ms support window at up to 60 fps.
        self.first, self.last = [], deque(maxlen=32)
        self.contacts = []

    def _recover(self):
        # One ordinary confirmed hit and exactly two distinct finite gate
        # contacts in this uninterrupted track. Never revise a paired trip,
        # choose among competing routes or bypass a same-gate return guard.
        if len(self.hits) != 1 or len(self.contacts) != 2 or not self.last[-1].confirmed:
            return None
        hit = self.hits[0]
        entry, exit = self.contacts
        if not hit["allowed"] or entry == exit:
            return None
        route = self.routes.get((entry, exit))
        if not route or route["blind"]:
            return None
        if hit["role"] == "exit" and hit["gate"] == exit:
            name, role, samples = entry, "entry", self.first
        elif hit["role"] == "entry" and hit["gate"] == entry:
            name, role, samples = exit, "exit", list(reversed(self.last))
        else:
            return None
        gate, line, _ = next(item for item in self.lines if item[0]["name"] == name)
        if gate["role"] not in ("both", role):
            return None
        endpoint = _endpoint_crossing(gate, line, samples, role)
        if not endpoint:
            return None
        start, end = (endpoint, hit) if role == "entry" else (hit, endpoint)
        if start["frame_after"] >= end["frame_before"] or not 0 < end["us"] - start["us"] <= self.limit:
            return None
        if self.quality is not None:
            self.quality[f"{role}:{name}"] += 1
            self.quality[f"recovered_{role}"] += 1
        return dict(_event("", start, end, route), recovered=role)

    def _clipped_marker(self):
        # An isolated truncated gate can support an exception for a human
        # when another ID has the other half. It can never form a movement
        # with another clipped fragment. Only retain fully confirmed tracks.
        if self.quality is None or self.hits or len(self.contacts) != 1 or len(self.first) < 8:
            return
        name = self.contacts[0]
        gate, line, _ = next(item for item in self.lines if item[0]["name"] == name)
        for role, samples in (("entry", self.first), ("exit", list(reversed(self.last)))):
            if gate["role"] not in ("both", role) or not all(s.confirmed for s in samples[:8]):
                continue
            hit = _endpoint_crossing(gate, line, samples, role, corroborated=False)
            if hit:
                self.hits.append(dict(hit, role=role, allowed=True, clipped=True))
                return

    def flush(self):
        recovered = self._recover()
        if recovered:
            self.events.append(recovered)
        else:
            self._clipped_marker()
            prior = len(self.events)
            self.events.extend(_pair(self.hits, self.cleared, self.routes, self.limit))
            if (
                self.quality is not None
                and len(self.hits) == len(self.contacts) == 1
                and len(self.events) == prior + 1
            ):
                event = self.events[-1]
                if self.hits[0].get("clipped"):
                    event["clipped_gate"] = self.hits[0]["role"]
                if event["reason"] == "entry_without_exit":
                    event["_fragment"] = tuple(self.last)[-8:]
                elif event["reason"] == "exit_without_entry":
                    event["_fragment"] = tuple(self.first[:8])
        self.states.clear()
        self.protected.clear()
        self.hits.clear()
        self.cleared.clear()
        self.first.clear()
        self.last.clear()
        self.contacts.clear()

    def observe(self, frame, elapsed, box, confirmed, now):
        if box is None:
            if self.states:
                self.flush()
            return
        l, t, r, b = box
        point = ((l + r) / 2, b)
        # Propagate a line-level change of identity to the whole traversal.
        for gate, line, guard in self.lines:
            name = gate["name"]
            before = self.protected.get(name) if guard else self.states.get(name)
            if before and frame - before["last_frame"] >= 3:
                cfg = guard or line
                if _discontinuous_return(cfg, before, frame, point, _distance(cfg, point), r - l, b - t):
                    self.flush()
                    self.events.append(_marker("possible_identity_jump", frame, elapsed))
                    break
        sample = _Sample(frame, elapsed, point, tuple(box), confirmed)
        if len(self.first) < self.last.maxlen:
            self.first.append(sample)
        for gate, line, guard in self.lines:
            name = gate["name"]
            if (
                self.last
                and len(self.contacts) < 3
                and _intersection(line, self.last[-1].point, point) is not None
            ):
                self.contacts.append(name)
            self.states[name], crossings = _advance_validated(
                line,
                self.states.get(name),
                box=box,
                frame_id=frame,
                timestamp=now,
                confirmed=confirmed,
                copy_state=False,
            )
            for event in crossings:
                role = "entry" if event["direction"] == gate["enter_direction"] else "exit"
                time = (datetime.fromisoformat(event["crossed_at"]) - EPOCH) // MICROSECOND
                allowed = gate["role"] in ("both", role)
                if self.quality is not None:
                    # Confirmation can arrive several frames after crossing.
                    # Omit expired evidence rather than using a later vehicle box.
                    for after, before in pairwise(reversed(self.last)):
                        if before.frame == event["frame_before"] and after.frame == event["frame_after"]:
                            _attach_bracket(event, line, before, after)
                            break
                    self.quality[f"{role}:{name}"] += 1
                    if not allowed:
                        self.quality[f"wrong_direction:{name}"] += 1
                self.hits.append(dict(event, role=role, gate=name, us=time, allowed=allowed))
            if guard:
                # Mapped same-line reversals require a second, independently
                # rearmed passage. A few pixels of jitter cannot prove a U-turn.
                self.protected[name], checks = _advance_validated(
                    guard,
                    self.protected.get(name),
                    box=box,
                    frame_id=frame,
                    timestamp=now,
                    confirmed=confirmed,
                    copy_state=False,
                )
                for event in checks:
                    self.cleared.add(_signature(dict(event, gate=name)))
        self.last.append(sample)


def _paths(observations, placements, routes, limit, view, quality):
    """Expire inactive state without waiting for the end of a long recording.

    A track can recur after a hole. Keep only its ID to signal that gap. Gate
    and traversal state are rebuilt from subsequent observed boxes.
    """
    active = OrderedDict()
    seen = set()
    last = None
    for frame, elapsed, tid, box, confirmed in _checked(observations):
        while active and elapsed - next(iter(active.values()))[0].last_time > MAX_GAP:
            old, (path, matchers) = active.popitem(last=False)
            yield old, path, matchers
        if tid not in active:
            matchers = [
                _Matcher(lines, routes, limit, quality if i == 0 else None)
                for i, lines in enumerate(placements)
            ]
            if tid in seen and matchers:
                matchers[0].events.append(_marker("observation_gap", frame, elapsed))
            active[tid] = (_Path(), matchers)
            seen.add(tid)
        path, matchers = active[tid]
        active.move_to_end(tid)
        path.add(frame, elapsed, box, confirmed)
        quality["observations"] += 1
        if matchers:
            if elapsed != last:
                now = EPOCH + timedelta(microseconds=elapsed)
                last = elapsed
            anchor = view.box(box) if view else box
            if anchor is None:
                quality["outside_projection"] += 1
            for matcher in matchers:
                matcher.observe(frame, elapsed, anchor, confirmed, now)
    for tid, (path, matchers) in active.items():
        yield tid, path, matchers
    quality["tracks"] = len(seen)


def suggest(observations):
    """Propose independent entry/exit gates for operator verification."""
    estimator = Suggestions()
    for _, path, _ in _paths(observations, (), {}, 0, None, Counter()):
        if path.confirmed:
            estimator.add(path.points)
    return estimator.gates()


def _sensitivity(matchers, quality):
    # Trips on one continuous track do not overlap. Match by the same route
    # AND positive temporal overlap, so a later traversal cannot mask a miss.
    central = [m for m in matchers[0].events if m["kind"] == "movement"]
    for matcher in matchers[1:]:
        alternate = [m for m in matcher.events if m["kind"] == "movement"]
        j = hits = 0
        for row in central:
            while j < len(alternate) and alternate[j]["exit_us"] <= row["entry_us"]:
                j += 1
            if (
                j < len(alternate)
                and alternate[j]["entry_us"] < row["exit_us"]
                and alternate[j]["route_id"] == row["route_id"]
            ):
                hits += 1
                j += 1
            else:
                row["unstable"] = True
        quality["sensitivity_only"] += len(alternate) - hits
    quality["unstable_movements"] += sum(row["unstable"] for row in central)


def recount(plan, observations, *, sensitivity=False):
    """Replay one session exactly once. Return image-space evidence, never predicted boxes.

    The optional two ±1% placements are diagnostics only. sensitivity_only
    counts added trips across both trials, not unique physical vehicles.
    Keep the archived result and review identity separate from these events.
    """
    plan = validate_plan(plan)
    view = GroundPlane(plan["perspective"]) if plan["perspective"] else None
    routes = {(r["origin"], r["destination"]): r for r in plan["routes"]}
    limit = round(plan["max_travel_seconds"] * 1_000_000)
    placements = [_lines(plan, view, delta) for delta in ((0, -0.01, 0.01) if sensitivity else (0,))]
    quality = Counter(
        observations=0,
        tracks=0,
        movements=0,
        exceptions=0,
        unstable_movements=0,
        sensitivity_only=0,
        outside_projection=0,
    )
    for gate in plan["gates"]:
        for role in ("entry", "exit", "wrong_direction"):
            quality[f"{role}:{gate['name']}"] = 0
    ordinals, estimator, events = Counter(), Suggestions(), []
    for tid, path, matchers in _paths(observations, placements, routes, limit, view, quality):
        if not path.confirmed:
            quality["unconfirmed_fragments"] += 1
            continue
        estimator.add(path.points)
        for matcher in matchers:
            matcher.flush()
            for candidate in matcher.events:
                path.check_identity(candidate)
        if sensitivity:
            _sensitivity(matchers, quality)
        for event in matchers[0].events:
            if plan["kind"] != "weaving" or event["kind"] != "movement":
                event.pop("entry_crossing", None)
                event.pop("exit_crossing", None)
            if view or event["kind"] != "movement":
                # Projected sizes are synthetic clearance information only.
                event.pop("entry_box", None)
                event.pop("exit_box", None)
            ordinals[tid] += 1
            event.update(track_id=tid, ordinal=ordinals[tid], path=path.trace(event))
            quality[event["kind"] + "s"] += 1
            if event["reason"]:
                quality[event["reason"]] += 1
            events.append(event)
    quality["recovery_candidates"] = annotate(events, plan)
    mark_dividers(events, plan, quality, sensitivity=sensitivity)
    events.sort(
        key=lambda e: (
            e["exit_us"] if e["exit_us"] is not None else e["entry_us"],
            e["track_id"],
            e["ordinal"],
        )
    )
    return dict(events=events, suggestions=estimator.gates(), quality=dict(quality))
