"""Bounded, source-timed experimental section-speed measurements.

No calibration is enabled by default. Image-linear crossing interpolation is an
estimate, not physical validation; every result remains field_accepted=False.
The caller must supply ordered current motion-tracker observations, and start a
new source epoch on reconnect or timeline reset. No wall clock or FPS is used.
"""
from __future__ import annotations

from collections import Counter, OrderedDict
from copy import deepcopy
from dataclasses import dataclass, field
from fractions import Fraction
import hashlib
import json
import math
from typing import Any, Mapping

ALGORITHM = "section_speed_image_linear_v1"
VEHICLE_LABELS = frozenset({"car", "motorcycle", "bus", "truck"})


def _hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


def _number(value: Any, name: str, *, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be finite numeric")
    try:
        result = float(value)
    except OverflowError:
        raise ValueError(f"{name} exceeds finite numeric range") from None
    if not math.isfinite(result) or (positive and result <= 0):
        raise ValueError(f"{name} must be finite{' positive' if positive else ''}")
    return result


def _point(value: Any) -> tuple[float, float]:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError("Point requires normalized x,y")
    result = tuple(_number(v, "coordinate") for v in value)
    if any(v < 0 or v > 1 for v in result):
        raise ValueError("Coordinates must be normalized 0..1")
    return result


def _gate(value: Any) -> tuple[tuple[float, float], tuple[float, float]]:
    if isinstance(value, Mapping):
        if "start" not in value or "end" not in value:
            raise ValueError("Gate requires start and end")
        value = [value["start"], value["end"]]
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError("Gate requires two endpoints")
    a, b = map(_point, value)
    if a == b or any(v <= 0 or v >= 1 for p in (a, b) for v in p):
        raise ValueError("Gates must be finite, nonzero and strictly inside the image")
    return a, b


def _side(point, gate):
    a, b = gate
    dx, dy = b[0] - a[0], b[1] - a[1]
    return (dx * (point[1] - a[1]) - dy * (point[0] - a[0])) / math.hypot(dx, dy)


def _intersects(a, b):
    """Reject touching, intersecting or collinear measurement gates."""
    def orientation(p, q, r):
        return (q[0]-p[0])*(r[1]-p[1])-(q[1]-p[1])*(r[0]-p[0])
    def on(p, q, r):
        return (min(p[0], q[0]) <= r[0] <= max(p[0], q[0])
                and min(p[1], q[1]) <= r[1] <= max(p[1], q[1]))
    x, y, u, v = orientation(*a, b[0]), orientation(*a, b[1]), orientation(*b, a[0]), orientation(*b, a[1])
    return (x*y < 0 and u*v < 0) or any(
        abs(o) < 1e-12 and on(*g, p)
        for o, g, p in ((x, a, b[0]), (y, a, b[1]), (u, b, a[0]), (v, b, a[1])))


def validate_calibration(value: Mapping[str, Any]) -> dict[str, Any]:
    """Return an owned canonical experimental calibration; never grant approval."""
    if not isinstance(value, Mapping):
        raise ValueError("Calibration must be an object")
    identity = value.get("calibration_id", value.get("id"))
    if not isinstance(identity, str) or not identity.strip() or len(identity) > 256:
        raise ValueError("Calibration id required")
    version = value.get("version")
    if type(version) is not int or version < 1:
        raise ValueError("Calibration version must be positive integer")
    gates = [_gate(value.get(key)) for key in ("gate_a", "gate_b")]
    if _intersects(*gates):
        raise ValueError("Measurement gates must be distinct and disjoint")
    result = {"calibration_id": identity, "version": version,
              "gate_a": gates[0], "gate_b": gates[1],
              "distance_m": _number(value.get("distance_m"), "distance_m", positive=True),
              "max_gap_s": _number(value.get("max_gap_s"), "max_gap_s", positive=True),
              "max_traversal_s": _number(value.get("max_traversal_s"), "max_traversal_s", positive=True),
              "side_epsilon": _number(value.get("side_epsilon", 1e-6), "side_epsilon"),
              "anchor": "bbox_bottom_center", "status": "draft", "test_only": True,
              "field_accepted": False}
    if not 0 <= result["side_epsilon"] < 0.01:
        raise ValueError("side_epsilon must be in [0,0.01)")
    result["geometry_sha256"] = _hash({k: result[k] for k in
        ("gate_a", "gate_b", "anchor")})
    result["calculation_sha256"] = _hash(result)
    return result


def _clock(value: Any):
    if not isinstance(value, Mapping):
        raise ValueError("source_time_missing")
    epoch, pts = value.get("epoch"), value.get("pts")
    if not isinstance(epoch, str) or not epoch or len(epoch) > 256:
        raise ValueError("source_epoch_missing")
    if type(pts) is not int or not -(2**63) <= pts < 2**63:
        raise ValueError("source_pts_invalid")
    num, den = value.get("time_base_num"), value.get("time_base_den")
    if num is not None or den is not None:
        if type(num) is not int or type(den) is not int or not 0 < num < 2**63 or not 0 < den < 2**63:
            raise ValueError("source_time_base_invalid")
        base = Fraction(num, den)
        if "time_base" in value:
            try:
                if Fraction(value["time_base"]) != base:
                    raise ValueError("source_time_base_conflict")
            except (TypeError, ZeroDivisionError):
                raise ValueError("source_time_base_invalid") from None
    else:
        raw = value.get("time_base")
        if not isinstance(raw, str) or len(raw) > 64:
            raise ValueError("source_time_base_invalid")
        try:
            base = Fraction(raw)
        except (ValueError, ZeroDivisionError):
            raise ValueError("source_time_base_invalid") from None
        if base <= 0 or base.numerator >= 2**63 or base.denominator >= 2**63:
            raise ValueError("source_time_base_invalid")
    canonical = {"epoch": epoch, "pts": pts, "time_base_num": base.numerator,
                 "time_base_den": base.denominator, "time_base": str(base)}
    return pts * base, canonical


@dataclass
class _Observation:
    frame_id: int
    time: Fraction
    clock: dict
    point: tuple

    def evidence(self):
        return {"frame_id": self.frame_id, "source_time": dict(self.clock),
                "point": list(self.point)}


@dataclass
class _Track:
    last: _Observation
    label: str
    continuity: Any
    sides: dict = field(default_factory=dict)
    pending: dict | None = None
    latest: dict | None = None


class SpeedTracker:
    """One ordered camera/session/epoch stream; only crossing brackets are kept.

    Repeated exact latest-frame requests return the same detached result. IDs
    derive from the first crossing's source observations, not trace-file bytes,
    approval text, counters or processing time. Persistence must enforce ID plus
    payload hash equality; this class is not a durable replay checkpoint.
    """
    def __init__(self, calibration: Mapping[str, Any] | None = None, *, max_tracks: int = 4096):
        if type(max_tracks) is not int or not 1 <= max_tracks <= 100000:
            raise ValueError("max_tracks must be integer 1..100000")
        self._calibration = validate_calibration(calibration) if calibration is not None else None
        self.max_tracks = max_tracks
        self._tracks: OrderedDict[str, _Track] = OrderedDict()
        self._context = None
        self._last_time = None
        self._last_frame = None
        self._last_fingerprint = None
        self._last_result = None

    @property
    def calibration(self):
        """Detached snapshot: callers cannot mutate the active calibration."""
        return deepcopy(self._calibration)

    @property
    def track_count(self):
        return len(self._tracks)

    def reset(self, reason="explicit_reset"):
        diagnostics = [{"track_id": key, "reason": reason} for key in self._tracks]
        self._tracks.clear()
        self._context = self._last_time = self._last_frame = None
        self._last_fingerprint = self._last_result = None
        return diagnostics

    def observe_frame(self, *, camera_id, session_id, frame_id, source_time,
                      boxes=None, objects=None, tracking=None):
        if boxes is not None and objects is not None:
            raise ValueError("Supply boxes or objects, not both")
        rows = boxes if boxes is not None else (objects if objects is not None else [])
        if not isinstance(rows, list) or len(rows) > 100000:
            raise ValueError("boxes must be bounded list")
        result = {"measurements": [], "tracks": {}, "diagnostics": [],
                  "field_accepted": False, "state": "disabled" if self._calibration is None else "experimental"}
        if self._calibration is None:
            result["diagnostics"].append({"reason": "calibration_missing"})
            return result
        if any(not isinstance(v, str) or not v or len(v) > 256 for v in (camera_id, session_id)):
            raise ValueError("camera_id and session_id required")
        if type(frame_id) is not int or frame_id < 1:
            raise ValueError("frame_id must be positive integer")
        try:
            now, clock = _clock(source_time)
        except ValueError as error:
            result["diagnostics"].extend(self.reset(str(error)))
            result["diagnostics"].append({"reason": str(error)})
            return result
        if tracking is not None and (not isinstance(tracking, Mapping)
                or tracking.get("algorithm") not in {"motion_v1", "motion_v2"}):
            result["diagnostics"].extend(self.reset("motion_observations_required"))
            result["diagnostics"].append({"reason": "motion_observations_required"})
            return result
        context = (camera_id, session_id, clock["epoch"], clock["time_base"])
        try:
            fingerprint = _hash([context, frame_id, clock, rows, tracking])
        except (ValueError, TypeError):
            result["diagnostics"].extend(self.reset("invalid_observation_payload"))
            result["diagnostics"].append({"reason": "invalid_observation_payload"})
            return result
        if context == self._context and frame_id == self._last_frame and fingerprint == self._last_fingerprint:
            return deepcopy(self._last_result)
        if context != self._context:
            result["diagnostics"].extend(self.reset("source_context_changed"))
        elif self._last_time is not None and (now <= self._last_time or frame_id <= self._last_frame):
            result["diagnostics"].extend(self.reset("nonmonotonic_or_conflicting_frame"))
            result["diagnostics"].append({"reason": "nonmonotonic_or_conflicting_frame"})
            return result
        self._context = context
        seen = set()
        ids = [str(r.get("track_id")) for r in rows if isinstance(r, Mapping)]
        duplicates = {key for key, count in Counter(ids).items() if count > 1}
        for row in rows:
            if not isinstance(row, Mapping):
                result["diagnostics"].append({"reason": "invalid_observation"})
                continue
            raw_id = row.get("track_id")
            key = str(raw_id)
            if not isinstance(raw_id, (str, int)) or isinstance(raw_id, bool) or not key or len(key) > 256:
                result["diagnostics"].append({"reason": "invalid_track_id"})
                continue
            seen.add(key)
            reason = None
            if key in duplicates:
                reason = "duplicate_track_observation"
            elif row.get("observed") is not True or row.get("confirmed") is not True:
                reason = "current_confirmed_observation_required"
            elif row.get("continuous") is False:
                reason = "track_discontinuity"
            elif row.get("label") not in VEHICLE_LABELS:
                reason = "ineligible_vehicle_label"
            try:
                box = row.get("box")
                if not isinstance(box, (list, tuple)) or len(box) != 4:
                    raise ValueError()
                x1, y1 = _point(box[:2]); x2, y2 = _point(box[2:])
                if x1 >= x2 or y1 >= y2:
                    raise ValueError()
                anchor = ((x1+x2)/2, y2)
            except (ValueError, TypeError):
                reason = reason or "invalid_observed_box"
            if reason:
                self._tracks.pop(key, None)
                result["diagnostics"].append({"track_id": key, "reason": reason})
                result["tracks"][key] = self._status(None, reason)
                continue
            observation = _Observation(frame_id, now, clock, anchor)
            state = self._tracks.get(key)
            if state is not None:
                gap = float(now-state.last.time)
                if (gap > self._calibration["max_gap_s"] or row.get("continuity_id") != state.continuity
                        or row["label"] != state.label):
                    reason = "observation_gap" if gap > self._calibration["max_gap_s"] else "track_discontinuity"
                    result["diagnostics"].append({"track_id": key, "reason": reason})
                    state = None
            if state is None:
                if key not in self._tracks and len(self._tracks) >= self.max_tracks:
                    victim, _ = self._tracks.popitem(last=False)
                    result["diagnostics"].append({"track_id": victim, "reason": "track_capacity_eviction"})
                state = _Track(observation, row["label"], row.get("continuity_id"))
                self._tracks[key] = state
            if state.pending and float(now-state.pending["_time"]) > self._calibration["max_traversal_s"]:
                result["diagnostics"].append({"track_id": key, "reason": "traversal_timeout"})
                state.pending = None
            crossings = []
            for gate_name in ("a", "b"):
                crossing = self._cross(state, observation, gate_name)
                if crossing:
                    crossings.append(crossing)
            if len(crossings) > 1:
                state.pending = None
                result["diagnostics"].append({"track_id": key, "reason": "two_gates_in_one_observation_gap"})
            elif crossings:
                crossing = crossings[0]
                if state.pending is None:
                    state.pending = crossing
                elif crossing["gate"] == state.pending["gate"]:
                    state.pending = None
                    result["diagnostics"].append({"track_id": key, "reason": "same_gate_return_incomplete"})
                else:
                    measurement = self._measurement(context, key, state.label, state.pending, crossing)
                    state.pending = None
                    if measurement is not None:
                        result["measurements"].append(measurement)
                        state.latest = measurement
                    else:
                        result["diagnostics"].append({"track_id": key, "reason": "measurement_numeric_or_duration_invalid"})
            state.last = observation
            self._tracks.move_to_end(key)
            result["tracks"][key] = self._status(state, reason)
        for key in list(self._tracks):
            if key not in seen:
                self._tracks.pop(key)
                result["diagnostics"].append({"track_id": key, "reason": "track_not_observed"})
        self._last_frame, self._last_time = frame_id, now
        self._last_fingerprint, self._last_result = fingerprint, deepcopy(result)
        return result

    def _status(self, state, reason=None):
        latest = state.latest if state else None
        return {"speed_kmh": latest["speed_kmh"] if latest else None,
                "measurement_id": latest["measurement_id"] if latest else None,
                "quality": latest["quality"] if latest else "unavailable",
                "reason": reason or ("awaiting_second_gate" if state and state.pending else
                                      "experimental_estimate" if latest else "awaiting_gate_crossings"),
                "field_accepted": False}

    def _cross(self, state, observation, name):
        gate = self._calibration[f"gate_{name}"]
        distance = _side(observation.point, gate)
        if abs(distance) <= self._calibration["side_epsilon"]:
            return None  # Touch is not a crossing until the opposite stable side is observed.
        previous = state.sides.get(name)
        state.sides[name] = (observation, distance)
        if previous is None or previous[1]*distance >= 0:
            return None
        before, d0 = previous
        if float(observation.time-before.time) > self._calibration["max_gap_s"]:
            return None
        weight = d0/(d0-distance)
        point = tuple(a+weight*(b-a) for a, b in zip(before.point, observation.point))
        start, end = gate
        dx, dy = end[0]-start[0], end[1]-start[1]
        along = ((point[0]-start[0])*dx+(point[1]-start[1])*dy)/(dx*dx+dy*dy)
        if not 0 < along < 1:
            return None
        crossing_time = before.time + (observation.time-before.time)*Fraction(weight)
        return {"gate": name, "before": before.evidence(), "after": observation.evidence(),
                "weight": weight, "point": list(point), "source_seconds": float(crossing_time),
                "source_seconds_rational": str(crossing_time), "bracket_gap_seconds": float(observation.time-before.time),
                "_time": crossing_time, "_before_time": before.time, "_after_time": observation.time}

    def _measurement(self, context, track_id, label, first, second):
        elapsed = float(second["_time"]-first["_time"])
        if elapsed <= 0 or elapsed > self._calibration["max_traversal_s"]:
            return None
        def public(crossing):
            return {k: deepcopy(v) for k, v in crossing.items() if not k.startswith("_")}
        identity = {"camera_id": context[0], "session_id": context[1], "source_epoch": context[2],
                    "track_id": track_id, "section_geometry_sha256": self._calibration["geometry_sha256"],
                    "first_gate": first["gate"],
                    "first_before": {k: first["before"][k] for k in ("frame_id", "source_time")},
                    "first_after": {k: first["after"][k] for k in ("frame_id", "source_time")}}
        measurement_id = _hash(identity)
        shortest = float(second["_before_time"]-first["_after_time"])
        longest = float(second["_after_time"]-first["_before_time"])
        factor = 3.6*self._calibration["distance_m"]
        speed = factor/elapsed
        lower = factor/longest
        upper = factor/shortest if shortest > 0 else None
        if any(not math.isfinite(v) or v <= 0 for v in (speed, lower)
               + (() if upper is None else (upper,))):
            return None
        result = {"measurement_id": measurement_id, "traversal_id": measurement_id,
                  "camera_id": context[0], "session_id": context[1], "source_epoch": context[2],
                  "track_id": track_id, "label": label, "direction": f"{first['gate']}_to_{second['gate']}",
                  "calibration_id": self._calibration["calibration_id"], "calibration_version": self._calibration["version"],
                  "calibration": deepcopy(self._calibration), "algorithm": ALGORITHM,
                  "distance_m": self._calibration["distance_m"], "elapsed_seconds": elapsed,
                  "speed_kmh": speed, "crossings": [public(first), public(second)],
                  "timing_bounds": {"duration_min_s": max(0.0, shortest), "duration_max_s": longest,
                      "speed_min_kmh": lower, "speed_max_kmh": upper,
                      "scope": "crossing_brackets_only_excludes_distance_geometry_identity_error"},
                  "quality": "experimental_estimate" if shortest > 0 else "experimental_unbounded_timing",
                  "field_accepted": False, "test_only": True,
                  "limitations": ["distance_not_independently_verified", "image_linear_interpolation",
                                  "bbox_contact_proxy", "tracking_identity_not_ground_truth"]}
        result["payload_sha256"] = _hash(result)
        return result
