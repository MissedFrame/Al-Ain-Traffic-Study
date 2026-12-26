"""Transverse gate placement and OD sensitivity on weaving layouts."""

import unittest
from traffic_api.tmc_engine import recount, validate_plan


def split_plan():
    gates = []
    for prefix, y, role in (("In", 0.3, "entry"), ("Out", 0.7, "exit")):
        for x, u, i in ((0.1, 0.49999, 1), (0.50001, 0.9, 2)):
            gates.append(
                dict(
                    name=prefix + str(i),
                    role=role,
                    line=[x, y, u, y],
                    enter_direction="negative_to_positive" if role == "entry" else "positive_to_negative",
                )
            )
    routes = [
        dict(origin=f"In{i}", destination=f"Out{j}", turn="Change" if i != j else "Through")
        for i in (1, 2)
        for j in (1, 2)
    ]
    return validate_plan(dict(kind="weaving", gates=gates, routes=routes))


def path(start, end):
    for i in range(13):
        y = 0.2 + i * 0.05
        x = start + (end - start) * (y - 0.3) / 0.4
        yield i + 1, i * 40000, 1, [x - 0.04, y - 0.06, x + 0.04, y], True


class LaneDividers(unittest.TestCase):
    def test_boundary_is_flagged_once_at_interpolated_contact(self):
        for x, y, risk in [
            (0.35, 0.34, None),
            (0.495, 0.60, "entry"),
            (0.63, 0.506, "exit"),
            (0.495, 0.495, "both"),
        ]:
            with self.subTest(x=x, y=y):
                result = recount(split_plan(), path(x, y), sensitivity=True)
                (e,) = [v for v in result["events"] if v["kind"] == "movement"]
                self.assertEqual(e.get("lane_boundary"), risk)
                self.assertAlmostEqual(e["entry_crossing"][0], x)
                self.assertAlmostEqual(e["exit_crossing"][0], y)
                self.assertEqual(result["quality"]["lane_boundary_movements"], int(bool(risk)))
                self.assertEqual(result["quality"]["unstable_movements"], int(bool(risk)))

    def test_single_contact_does_not_assign_two_lanes(self):
        for x, y, n in [(0.35, 0.65, 1), (0.65, 0.35, 1), (0.50, 0.50, 0)]:
            result = recount(split_plan(), path(x, y), sensitivity=True)
            self.assertEqual(result["quality"]["movements"], n)
            if n:
                (e,) = [e for e in result["events"] if e["kind"] == "movement"]
                self.assertNotEqual(e["origin"][-1], e["destination"][-1])

    def test_opposing_edges_inside_central_third_held_even_without_sensitivity(self):
        for x, y in ((0.495, 0.505), (0.512, 0.488)):
            for enabled in (True, False):
                with self.subTest(x=x, y=y, sensitivity=enabled):
                    result = recount(split_plan(), path(x, y), sensitivity=enabled)
                    (e,) = result["events"]
                    self.assertEqual((e["kind"], e["reason"]), ("exception", "ambiguous_lane_assignment"))
                    self.assertTrue(e["route_id"])
                    self.assertLess(e["entry_frame"], e["exit_frame"])
                    q = result["quality"]
                    self.assertEqual((q["movements"], q["exceptions"], q["unstable_movements"]), (0, 1, 0))
                    self.assertEqual(q["ambiguous_lane_assignment"], 1)
                    self.assertEqual(q["lane_boundary_movements"], 0)

    def test_opt_out_and_non_weaving(self):
        for kind, sensitivity in [("turning", True), ("weaving", False)]:
            p = split_plan() | dict(kind=kind)
            result = recount(p, path(0.495, 0.495), sensitivity=sensitivity)
            self.assertNotIn("lane_boundary", result["events"][0])
