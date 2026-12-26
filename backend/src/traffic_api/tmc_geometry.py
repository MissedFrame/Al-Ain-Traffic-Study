"""Pure geometry for image-space TMC plans, ground rectification and gate suggestions."""

from collections import Counter
import math

from .turning_engine import _touches


class GroundPlane:
    """Rectify a clockwise rectangular road marking to a normalized square.

    Fit the inverse of the square-to-quadrilateral projectivity. Leave a border
    around the square for confirming crossings near its edges. This is a local
    image correction, not a metric distance or speed calibration.
    """

    def __init__(self, corners):
        if (
            not isinstance(corners, list)
            or len(corners) != 4
            or any(
                not isinstance(p, list)
                or len(p) != 2
                or any(type(a) not in (int, float) or not 0 <= a <= 1 for a in p)
                for p in corners
            )
        ):
            raise ValueError("Perspective needs four normalized image points")
        self.corners = [[float(a) for a in p] for p in corners]
        loop = self.corners * 2
        for i in range(4):
            (x, y), (u, v), (a, b) = loop[i : i + 3]
            if (u - x) * (b - y) - (v - y) * (a - x) < 0.001:
                raise ValueError("Choose four well spaced clockwise corners of a road rectangle")
        (x0, y0), (x1, y1), (x2, y2), (x3, y3) = self.corners
        dx, dy = x0 - x1 + x2 - x3, y0 - y1 + y2 - y3
        det = (x1 - x2) * (y3 - y2) - (y1 - y2) * (x3 - x2)
        g = (dx * (y3 - y2) - dy * (x3 - x2)) / det
        h = ((x1 - x2) * dy - (y1 - y2) * dx) / det
        a, b, c = x1 * (1 + g) - x0, x3 * (1 + h) - x0, x0
        d, e, f = y1 * (1 + g) - y0, y3 * (1 + h) - y0, y0
        # The homogeneous denominator at (0,0), (1,0), (1,1), (0,1)
        # cannot approach zero or reverse sign inside the calibrated region.
        depths = [1, 1 + g, 1 + g + h, 1 + h]
        if min(depths) < 0.02 * max(depths):
            raise ValueError("Perspective corners produce excessive distortion")
        self.inverse = (
            e - f * h,
            c * h - b,
            b * f - c * e,
            f * g - d,
            a - c * g,
            c * d - a * f,
            d * h - e * g,
            b * g - a * h,
            a * e - b * d,
        )

    def point(self, x, y):
        a, b, c, d, e, f, g, h, k = self.inverse
        z = g * x + h * y + k
        if z <= 1e-10:
            return None
        return 0.1 + 0.8 * (a * x + b * y + c) / z, 0.1 + 0.8 * (d * x + e * y + f) / z

    def line(self, line):
        result = []
        for i in (0, 2):
            point = self.point(*line[i : i + 2])
            if point is None or any(not 0.1 - 1e-9 <= v <= 0.9 + 1e-9 for v in point):
                raise ValueError("Place both ends of each gate inside the perspective rectangle")
            result.extend(point)
        return result

    def box(self, box):
        """Project the anchor. Use the local scale only for clearance checks."""
        l, t, r, b = box
        x = (l + r) / 2
        p = self.point(x, b)
        if p is None or not 0.001 < p[0] < 0.999 or not 0.001 < p[1] <= 1:
            return None
        # Scale infinitesimal image displacements along each axis. Projecting
        # the roof instead would place it on the road and can cross the horizon.
        dx, dy = self.point(x + 1e-6, b), self.point(x, b + 1e-6)
        if dx is None or dy is None:
            return None
        u, v = p
        w = min(u, 1 - u, max(0.0001, (r - l) * 500000 * math.dist(p, dx)))
        height = min(v, max(0.0001, (b - t) * 1000000 * math.dist(p, dy)))
        return (u - w, v - height, u + w, v)


def shift(gate, delta):
    """Move a gate along its entry normal. Clip the test to the image."""
    x, y, a, b = gate["line"]
    dist = math.hypot(a - x, b - y)
    if gate["enter_direction"] == "positive_to_negative":
        delta *= -1
    dx, dy = delta * (y - b) / dist, delta * (a - x) / dist
    dx = max(-min(x, a), min(dx, 1 - max(x, a)))
    dy = max(-min(y, b), min(dy, 1 - max(y, b)))
    return [max(0.0, min(1.0, z)) for z in (x + dx, y + dy, a + dx, b + dy)]


def overlap(a, b):
    return _touches(a[:2], a[2:], b[:2], b[2:])


def _dividers(plan):
    """Find shared lane ends and the unit vectors into the adjoining lanes."""
    if plan["kind"] != "weaving":
        return {}
    view = GroundPlane(plan["perspective"]) if plan["perspective"] else None
    ends = []
    near = {}
    for gate in plan["gates"]:
        line = view.line(gate["line"]) if view else gate["line"]
        for tip, far in ((line[:2], line[2:]), (line[2:], line[:2])):
            dx, dy = far[0] - tip[0], far[1] - tip[1]
            mag = math.hypot(dx, dy)
            for other, point, ux, uy in ends:
                if gate is other or math.dist(tip, point) > 0.01:
                    continue
                # Neighbouring lane segments extend away from a common
                # divider. Ignore perpendicular approaches and corners.
                if (dx * ux + dy * uy) / mag > -0.95:
                    continue
                for role in ("entry", "exit"):
                    if all(g["role"] in ("both", role) for g in (gate, other)):
                        near.setdefault((gate["name"], role), []).append((tip, dx / mag, dy / mag))
                        near.setdefault((other["name"], role), []).append((point, ux, uy))
            ends.append((gate, tip, dx / mag, dy / mag))
    return near


def lane_policy(plan):
    """Separate split-lane jobs from historical centre-only drafts."""
    return {"lane_policy": "divider-footprint-v1"} if _dividers(plan) else {}


def mark_dividers(events, plan, quality, *, sensitivity):
    """Distinguish side ambiguity from the optional 1% placement test.

    A long vehicle can appear to cross a lane stripe as its trailer comes
    into view. If both contacts are within a sixth of a box width of a
    divider, opposing lane directions are weak evidence of a switch.
    Hold those trips for review. Never infer or relabel the true lane.
    """
    near = _dividers(plan)
    if not near:
        return
    quality["lane_boundary_movements"] = 0
    for event in events:
        if event["kind"] != "movement":
            continue
        risk = set()
        sides = {"entry": [], "exit": []}
        for side, key in (("entry", "origin"), ("exit", "destination")):
            contact = event.get(side + "_crossing")
            if not contact:
                continue
            box = event.get(side + "_box")
            for tip, ux, uy in near.get((event[key], side), ()):
                distance = math.dist(contact, tip)
                if sensitivity and distance <= 0.01:
                    risk.add(side)
                # Image boxes cannot be directly compared with projected distances.
                if box and not plan["perspective"]:
                    left, top, right, bottom = box
                    extent = abs(ux) * (right - left) + abs(uy) * (bottom - top)
                    if distance <= extent / 6:
                        sides[side].append((ux, uy))
        if any(x * u + y * v < -0.95 for x, y in sides["entry"] for u, v in sides["exit"]):
            quality["movements"] -= 1
            quality["exceptions"] += 1
            quality["ambiguous_lane_assignment"] += 1
            quality["unstable_movements"] -= int(event["unstable"])
            event.update(
                kind="exception", reason="ambiguous_lane_assignment", unstable=False, lane_boundary="both"
            )
        elif risk:
            event["lane_boundary"] = next(iter(risk)) if len(risk) == 1 else "both"
            quality["lane_boundary_movements"] += 1
            if not event["unstable"]:
                quality["unstable_movements"] += 1
                event["unstable"] = True


class Suggestions:
    """Cluster well-supported beginnings and endings of observed paths.

    5% image cells and 16 angular sectors bound memory independently of video
    duration. Nearby votes are combined before selecting non-overlapping lines.
    Suggestions never add routes or modify the submitted plan.
    """

    def __init__(self):
        self.bins = Counter()

    def add(self, path):
        if len(path) < 6:
            return
        for role, seq in (("entry", path), ("exit", path[::-1])):
            # Start several samples inside an observed trajectory so that
            # real measurements can support both sides of a crossing.
            x0, y0 = seq[0][1:]
            target = next((p for p in seq[4:] if math.dist((x0, y0), p[1:]) >= 0.09), None)
            if target is None:
                continue
            dx, dy = target[1] - x0, target[2] - y0
            x, y = x0 + 0.5 * dx, y0 + 0.5 * dy
            sector = round(math.atan2(dy, dx) * 8 / math.pi) % 16
            self.bins[role, round(x * 20), round(y * 20), sector] += 1

    def gates(self):
        votes = []
        for key in self.bins:
            role, x, y, angle = key
            # Keep the support threshold in counts, not in relative volume.
            # This allows smaller but repeatable side movements to be proposed.
            n = sx = sy = sa = 0
            for a in range(x - 1, x + 2):
                for b in range(y - 1, y + 2):
                    for turn in (-1, 0, 1):
                        weight = self.bins[role, a, b, (angle + turn) % 16]
                        n += weight
                        sx += a * weight
                        sy += b * weight
                        sa += (angle + turn) * weight
            if n >= 3:
                votes.append((-n, role, sx / (20 * n), sy / (20 * n), math.pi * sa / (8 * n)))
        gates, centers = [], []
        for _, role, x, y, angle in sorted(votes):
            if any(math.dist((x, y), center) < 0.09 for center in centers):
                continue
            # Both endpoint vectors point into the junction. Reverse the
            # tangent so that these vectors cross negative to positive.
            dx, dy = math.sin(angle) * 0.06, -math.cos(angle) * 0.06
            line = [round(max(0.0, min(1.0, v)), 6) for v in (x - dx, y - dy, x + dx, y + dy)]
            if math.dist(line[:2], line[2:]) < 0.05 or any(overlap(g["line"], line) for g in gates):
                continue
            name = f"{role.title()}{len(gates) + 1}"
            gates.append(
                dict(name=name, arm=name, role=role, line=line, enter_direction="negative_to_positive")
            )
            centers.append((x, y))
        return gates
