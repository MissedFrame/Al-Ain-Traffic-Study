"""Shared field geometry and timing contract. Also imported by the isolated vision worker."""

from datetime import datetime
import math
import re

from .passage_engine import VEHICLE_LABELS, validate_config


def counting_line(points, *, allow_short_returns=False):
    if points is None:
        return None
    if not isinstance(points, list) or len(points) != 4:
        raise ValueError("Expected four normalized line coordinates")
    return validate_config(
        dict(
            algorithm="line_crossing_v1",
            anchor="bottom_center",
            start=points[:2],
            end=points[2:],
            deadband=0.005,
            stable_observations=2,
            max_gap_seconds=0.5,
            timezone_name="Asia/Dubai",
            positive_label="Positive",
            negative_label="Negative",
            eligible_labels=list(VEHICLE_LABELS),
            repeat_policy="every_stable_crossing" if allow_short_returns else "clear_before_return",
        )
    )


def _name(value):
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}", value)
        or value != value.strip()
    ):
        raise ValueError("Expected a short survey identifier")
    return value


def validate_movement(value):
    if not isinstance(value, dict) or value.keys() - {"kind", "gates", "routes", "max_travel_seconds"}:
        raise ValueError("Unexpected movement fields")
    kind, gates, routes = value.get("kind"), value.get("gates"), value.get("routes", [])
    if kind not in ("turning", "weaving") or not isinstance(gates, list) or not 2 <= len(gates) <= 12:
        raise ValueError("Configure turning or weaving with 2 to 12 gates")
    duration = value.get("max_travel_seconds", 120)
    if type(duration) not in (float, int) or not math.isfinite(duration) or not 0.1 <= duration <= 600:
        raise ValueError("Invalid movement time limit")
    roles, segments = {}, set()
    for gate in gates:
        if not isinstance(gate, dict) or gate.keys() - {"name", "line", "enter_direction", "role"}:
            raise ValueError("Unexpected movement gate fields")
        name = _name(gate.get("name"))
        line = counting_line(gate.get("line"))
        if not line or gate.get("enter_direction") not in ("positive_to_negative", "negative_to_positive"):
            raise ValueError("Specify a gate line and entry direction")
        points = frozenset((tuple(line["start"]), tuple(line["end"])))
        role = gate.get("role", "both")
        if (
            role not in ("both", "entry", "exit")
            or name.casefold() in {n.casefold() for n in roles}
            or points in segments
        ):
            raise ValueError("Invalid role or duplicate movement gate")
        roles[name] = role
        segments.add(points)
    if all(r == "entry" for r in roles.values()) or all(r == "exit" for r in roles.values()):
        raise ValueError("Both an entry and an exit must be possible")
    if not isinstance(routes, list) or len(routes) > 128 or (kind == "turning" and not routes):
        raise ValueError("Provide a route map for turning, with at most 128 routes")
    seen = set()
    for route in routes:
        if not isinstance(route, dict) or set(route) != {"origin", "destination", "turn"}:
            raise ValueError("Route requires origin, destination and turn")
        pair = _name(route["origin"]), _name(route["destination"])
        _name(route["turn"])
        if (
            pair in seen
            or roles.get(pair[0]) not in ("both", "entry")
            or roles.get(pair[1]) not in ("both", "exit")
        ):
            raise ValueError("Unknown, duplicate or impossible movement route")
        seen.add(pair)
    return value


def field_routes(movement):
    """Match the recorder's pair order when a weaving plan allows every distinct OD pair."""
    if movement.get("kind") != "weaving" or movement.get("routes", []) != []:
        return movement.get("routes", [])
    gates = movement["gates"]
    return [
        dict(origin=a["name"], destination=b["name"], turn="weaving")
        for a in gates
        for b in gates
        if a != b and a.get("role") != "exit" and b.get("role") != "entry"
    ]


def survey_settings(values):
    """Whitelist job metadata. Never send a camera address or credentials to inference."""
    settings = {}
    if values.get("movement") is not None:
        settings["movement"] = validate_movement(values["movement"])
    if values.get("calibration_id") is not None:
        settings["calibration_id"] = _name(values["calibration_id"])
    if values.get("sync_checked_at") is not None:
        stamp = values["sync_checked_at"]
        if not isinstance(stamp, str) or len(stamp) > 48 or datetime.fromisoformat(stamp).utcoffset() is None:
            raise ValueError("Expected a timezone-aware sync check time")
        settings["sync_checked_at"] = stamp
    for key, minimum in (("clock_offset_ms", -86400000), ("sync_uncertainty_ms", 0)):
        number = values.get(key)
        if number is not None:
            if type(number) is not int or not minimum <= number <= 86400000:
                raise ValueError("Invalid clock correction or uncertainty")
            settings[key] = number
    return settings


def example_geometry(kind):
    return dict(
        kind="weaving" if kind == "OD" else "turning",
        gates=[
            dict(name="A", line=[0.03, 0.44, 0.97, 0.44], enter_direction="negative_to_positive"),
            dict(name="B", line=[0.03, 0.56, 0.97, 0.56], enter_direction="positive_to_negative"),
        ],
        routes=[
            dict(origin="A", destination="B", turn="Through"),
            dict(origin="B", destination="A", turn="Through"),
        ],
    )
