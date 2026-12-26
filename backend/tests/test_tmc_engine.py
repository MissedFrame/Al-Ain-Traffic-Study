"""TMC replay uses only observed anchors. All fixtures in this file are synthetic."""

from copy import deepcopy
from itertools import chain
import json
import unittest

from traffic_api.tmc_engine import recount, suggest, validate_plan
from traffic_api.tmc_geometry import GroundPlane, overlap


def gate(name, y, direction="negative_to_positive", role="both"):
    return dict(name=name, line=[0.1, y, 0.9, y], enter_direction=direction, role=role)


def plan():
    return dict(
        kind="turning",
        gates=[gate("N", 0.3), gate("S", 0.7, "positive_to_negative")],
        routes=[dict(origin="N", destination="S", turn="Through")],
    )


def observations(ys=(0.2, 0.24, 0.35, 0.45, 0.56, 0.63, 0.78, 0.84), *, gap=100000, tid=7, confirmed_at=1):
    return [
        (
            i,
            (i - 1) * 100_000 + (gap - 100_000 if i >= 5 else 0),
            tid,
            [0.48, y - 0.05, 0.52, y],
            i >= confirmed_at,
        )
        for i, y in enumerate(ys, 1)
    ]


def movements(result):
    return [e for e in result["events"] if e["kind"] == "movement"]


class IdentityReviewTests(unittest.TestCase):
    def test_lost_identity_at_gate_remains_reviewable(self):
        rows = observations()
        # Keep both brackets for a reviewer, but do not combine unrelated
        # boxes into a classified trip across a long hole at the exit.
        rows = [(f + 6, us + 200000, *rest) if f >= 7 else (f, us, *rest) for f, us, *rest in rows]
        result = recount(plan(), rows, sensitivity=True)
        self.assertFalse(movements(result))
        (event,) = result["events"]
        self.assertEqual(event["reason"], "possible_identity_jump_at_gate")
        self.assertEqual((event["entry_frame"], event["exit_frame"]), (3, 13))
        self.assertEqual(result["quality"]["exceptions"], 1)

    def test_steady_fast_vehicle_is_preserved_but_a_reversal_is_held(self):
        # Constant 0.02 image-height per frame. A 200 ms detector gap
        # spans five steps, enough to move two whole vehicle lengths.
        rows = [
            (f, f * 40000, 7, [0.48, 0.15 + f * 0.02, 0.52, 0.20 + f * 0.02], True)
            for f in range(32)
            if f not in (23, 24, 25, 26)
        ]
        result = recount(plan(), rows, sensitivity=True)
        self.assertEqual(len(movements(result)), 1)
        self.assertEqual(movements(result)[0]["exit_before"], 22)
        self.assertEqual(movements(result)[0]["exit_frame"], 27)
        # Retain the same anchors but change subsequent travel direction.
        for f, _, _, box, _ in rows:
            if f > 27:
                box[1] = 0.69 - (f - 27) * 0.005
                box[3] = box[1] + 0.05
        self.assertEqual(recount(plan(), rows)["quality"]["possible_identity_jump_at_gate"], 1)

    def test_scale_jump_needs_poor_overlap_and_a_gate(self):
        rows = observations()
        rows[6][3][0] -= 0.10
        result = recount(plan(), rows)
        self.assertEqual(result["quality"]["possible_identity_jump_at_gate"], 1)
        self.assertEqual(len(movements(recount(plan(), observations()))), 1)

    def test_repeated_gaps_with_overlapping_boxes_still_need_enough_evidence(self):
        def trip(skipped):
            # Large boxes overlap even across a tracker handoff.
            for frame, us, tid, box, confirmed in observations():
                n = sum(frame >= cutoff for cutoff in (4, 5, 6))
                box[1] = max(0, box[3] - 0.28)
                yield frame + n * skipped, us + n * 100000, tid, box, confirmed

        result = recount(plan(), trip(4))
        self.assertEqual(result["quality"]["fragmented_traversal"], 1)
        self.assertEqual(movements(result), [])
        self.assertEqual(len(movements(recount(plan(), trip(1)))), 1)

    def test_multiple_long_holes_in_one_traversal(self):
        rows = observations()
        rows = [
            (f + 5 * n, us + 100000 * n, *rest) for f, us, *rest in rows for n in [int(f >= 4) + int(f >= 6)]
        ]
        result = recount(plan(), rows)
        self.assertEqual(result["quality"]["fragmented_traversal"], 1)
        self.assertFalse(movements(result))


class PlanTests(unittest.TestCase):
    def test_saved_tracks_allow_large_layout_and_queue_times(self):
        gates = [gate(f"G{i}", (i + 1) / 14) for i in range(13)]
        routes = [
            dict(origin=a["name"], destination=b["name"], turn="Return" if a is b else "Turn")
            for a in gates
            for b in gates
        ]
        raw = dict(kind="turning", gates=gates, routes=routes, max_travel_seconds=1800)
        cfg = validate_plan(raw)
        self.assertEqual(len(cfg["routes"]), 169)
        self.assertEqual(validate_plan(cfg), cfg)
        self.assertEqual(recount(cfg, [])["quality"]["movements"], 0)
        for value in (0.1, 86400):
            self.assertEqual(validate_plan(dict(raw, max_travel_seconds=value))["max_travel_seconds"], value)
        for value in (True, 0, -0.1, 86401):
            with self.assertRaises(ValueError):
                validate_plan(dict(raw, max_travel_seconds=value))
        for invalid in [
            dict(gates=gates[:-1] + [dict(gates[-1], name="g0")]),
            dict(routes=routes[:-1] + [routes[0]]),
        ]:
            with self.assertRaises(ValueError):
                validate_plan(raw | invalid)

    def test_archived_defaults_normalized_and_detached(self):
        raw = plan()
        cfg = validate_plan(raw)
        self.assertEqual(cfg, validate_plan(cfg))
        self.assertEqual((cfg["max_travel_seconds"], cfg["clock_offset_ms"]), (120.0, 0))
        self.assertFalse(cfg["clock_verified"])
        self.assertEqual(
            cfg["routes"][0], dict(id="R001", origin="N", destination="S", turn="Through", blind=False)
        )
        self.assertEqual(cfg["gates"][0]["arm"], "N")
        raw["gates"][0]["line"][0] = 0.25
        self.assertEqual(cfg["gates"][0]["line"][0], 0.1)

    def test_invalid_plan_fails_before_consuming_observations(self):
        def none():
            raise AssertionError("Should reject a bad plan before accessing observations")
            yield

        north, south = plan()["gates"]
        (route,) = plan()["routes"]
        for change in [
            {"kind": "other"},
            {"max_travel_seconds": float("nan")},
            {"clock_offset_ms": True},
            {"clock_offset_ms": 86400001},
            {"clock_verified": 1},
            {"unknown": 1},
            {"gates": [north, dict(south, name="n")]},
            {"gates": [dict(north, line=[0, 0, 1, 0.9]), south]},
            {"gates": [north, gate("S", 0.3)]},
            {"gates": [north, dict(south, line=[0.9, 0.3, 0.9, 0.4])]},
            {"gates": [north, dict(south, arm="")]},
            {"gates": [dict(north, role="exit"), south]},
            {"routes": []},
            {"routes": [dict(route, blind=1)]},
            {"routes": [dict(route, id="=cmd")]},
            {"routes": [dict(route, id="T"), dict(id="t", origin="S", destination="N", turn="Return")]},
            {"routes": [route, dict(route, turn="New")]},
            {"routes": [dict(route, origin="X")]},
        ]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                recount(plan() | change, none())

    def test_explicit_origin_destination_mappings_and_labels(self):
        cfg = plan() | dict(kind="weaving")
        cfg["routes"][0].update(id="East slip", turn="Slip / bypass")
        cfg["gates"][0]["arm"] = "طريق"
        self.assertEqual(movements(recount(cfg, observations()))[0]["route_id"], "East slip")
        with self.assertRaises(ValueError):
            validate_plan(dict(cfg, routes=[]))

    def test_invalid_observations(self):
        row = observations()[0]
        for items in [
            [row, row],
            [row, (1, 1, 8, row[3], True)],
            [row, (2, 0, 8, row[3], True)],
            [(2, 0, 8, row[3], True), (1, 10, 8, row[3], True)],
            [(1, 0, 0, row[3], True)],
            [(1, 0, 1, row[3], 1)],
            [(1, 0, 1, [0, 0, 1, float("nan")], True)],
            [(1, -5, 1, row[3], True)],
            [(1, 0, 1, [0.3, 0.4, 0.2, 0.9], True)],
        ]:
            with self.subTest(items=items), self.assertRaises(ValueError):
                recount(plan(), items)


class RecountTests(unittest.TestCase):
    def test_per_gate_counts_only_include_confirmed_nominal_hits(self):
        cfg = plan()
        cfg["gates"][1]["role"] = "exit"
        reverse = observations((0.86, 0.8, 0.65, 0.6, 0.54, 0.45, 0.22, 0.2), tid=8)
        rows = [
            x for group in zip(observations(), reverse, observations(tid=9, confirmed_at=10)) for x in group
        ]
        stats = recount(cfg, rows, sensitivity=True)["quality"]
        for key in ["entry:N", "exit:S", "entry:S", "exit:N", "wrong_direction:S"]:
            self.assertEqual(stats[key], 1)
        self.assertEqual(stats["wrong_direction:N"], 0)

    def test_interpolated_brackets_and_tentative_entry(self):
        raw = observations((0.2, 0.25, 0.35, 0.4, 0.6, 0.65, 0.75, 0.8), confirmed_at=8)
        out = recount(plan(), iter(raw))
        (trip,) = out["events"]
        self.assertEqual((trip["entry_us"], trip["exit_us"]), (150_000, 550_000))
        self.assertEqual(
            (trip["entry_before"], trip["entry_frame"], trip["exit_before"], trip["exit_frame"]), (2, 3, 6, 7)
        )
        self.assertEqual(
            (trip["ordinal"], trip["track_id"], trip["origin"], trip["destination"]), (1, 7, "N", "S")
        )
        self.assertEqual(trip["path"][0], [0.5, 0.2])
        self.assertEqual(json.loads(json.dumps(out)), out)
        self.assertEqual(recount(plan(), observations(confirmed_at=9))["events"], [])

    def test_contiguous_parts_and_interleaved_tracks(self):
        rows = [x for pair in zip(observations(), observations(tid=8)) for x in pair]
        baseline = recount(plan(), rows, sensitivity=True)
        self.assertEqual([e["track_id"] for e in baseline["events"]], [7, 8])
        for i in range(len(rows)):
            self.assertEqual(recount(plan(), chain(rows[:i], rows[i:]), sensitivity=True), baseline)
        self.assertEqual(recount(plan(), rows[:8])["quality"]["movements"], 0)
        self.assertEqual(recount(plan(), rows[8:])["quality"]["movements"], 0)

    def test_confirmation_order_cannot_reorder_crossings(self):
        left = dict(name="E", line=[0.8, 0.25, 0.8, 0.35], enter_direction="negative_to_positive")
        cfg = dict(
            kind="turning",
            gates=[dict(gate("N", 0.3), line=[0.15, 0.3, 0.65, 0.3]), left],
            routes=[dict(origin="N", destination="E", turn="Left")],
        )
        points = [
            (0.50, 0.22),
            (0.5, 0.22),
            (0.5, 0.303),
            (0.85, 0.303),
            (0.88, 0.303),
            (0.89, 0.34),
            (0.9, 0.34),
        ]
        rows = [
            (i, i * 100000, 7, [x - 0.02, y - 0.05, x + 0.02, y], True) for i, (x, y) in enumerate(points, 1)
        ]
        (trip,) = movements(recount(cfg, rows))
        self.assertLess(trip["entry_us"], trip["exit_us"])
        self.assertEqual((trip["entry_frame"], trip["exit_frame"]), (3, 4))

    def test_competing_entry_and_identity_gap_never_resolve_automatically(self):
        cfg = plan()
        cfg["gates"].append(gate("C", 0.5))
        cfg["routes"].append(dict(origin="C", destination="S", turn="Other"))
        result = recount(cfg, observations())
        self.assertEqual(movements(result), [])
        self.assertEqual(result["quality"]["competing_entries"], 1)
        simple = plan()
        result = recount(simple, observations()[:4] + observations(tid=9)[4:])
        self.assertEqual(movements(result), [])
        self.assertEqual(result["quality"]["exit_without_entry"], 1)
        self.assertEqual(result["quality"]["entry_without_exit"], 1)

    def test_monotone_endpoint_keeps_actual_brackets_and_confirmed_other_gate(self):
        for role, ys, expected in [
            ("entry", [0.29, 0.298, 0.302, 0.31, 0.32, 0.52, 0.63, 0.78, 0.84], (2, 3, 150_000)),
            ("exit", [0.19, 0.24, 0.35, 0.42, 0.68, 0.69, 0.698, 0.702, 0.71], (7, 8, 650_000)),
        ]:
            rows = observations(ys, confirmed_at=5)
            result = recount(plan(), rows, sensitivity=True)
            (trip,) = result["events"]
            self.assertEqual((trip["kind"], trip["recovered"]), ("movement", role))
            self.assertEqual(tuple(trip[f"{role}_{key}"] for key in ("before", "frame", "us")), expected)
            self.assertEqual(result["quality"][f"recovered_{role}"], 1)
            self.assertEqual(result["quality"]["entry:N"], 1)
            self.assertEqual(result["quality"]["exit:S"], 1)
            self.assertEqual(result["quality"]["exceptions"], 0)
            self.assertTrue(trip["unstable"])
            self.assertEqual(recount(plan(), rows)["events"], [dict(trip, unstable=False)])

    def test_fast_and_distant_clipped_crossings_need_independent_motion_support(self):
        for start in (
            [0.289, 0.302, 0.311, 0.322, 0.333],
            [0.2955, 0.297, 0.299, 0.301, 0.303, 0.306, 0.309],
        ):
            rows = observations(start + [0.54, 0.65, 0.78, 0.84], gap=100_000)
            rows = [(f, t // 2, k, b, c) for f, t, k, b, c in rows]
            (journey,) = movements(recount(plan(), rows))
            self.assertEqual(journey["recovered"], "entry")
            self.assertEqual(journey["entry_box"], rows[journey["entry_frame"] - 1][3])
            self.assertEqual(journey["exit_box"], rows[journey["exit_frame"] - 1][3])
            self.assertFalse(movements(recount(plan(), [(f, t, k, b, f != 1) for f, t, k, b, c in rows])))
        for weak in (
            [0.294, 0.302, 0.311, 0.322, 0.333],
            [0.28, 0.306, 0.307, 0.308, 0.309],
            [0.28, 0.302, 0.31, 0.308, 0.33],
        ):
            self.assertFalse(movements(recount(plan(), observations(weak + [0.54, 0.65, 0.78, 0.84]))))

    def test_weaving_contact_uses_intersection_and_bracket_box(self):
        rows = observations()
        (trip,) = movements(recount(dict(plan(), kind="weaving"), rows))
        self.assertAlmostEqual(trip["entry_crossing"][1], 0.3)
        self.assertAlmostEqual(trip["exit_crossing"][1], 0.7)
        self.assertEqual(trip["entry_box"], rows[2][3])
        self.assertNotIn("entry_crossing", movements(recount(plan(), rows))[0])

    def test_endpoint_recovery_rejects_weak_contacts_jitter_and_two_missing_gates(self):
        for start in (
            [0.298, 0.302, 0.31, 0.32],  # only one anchor on the approach
            [0.297, 0.298, 0.302, 0.31, 0.32],  # never outside band on approach
            [0.29, 0.298, 0.296, 0.302, 0.31, 0.32],  # reversal inside band
            [0.29, 0.298, 0.302, 0.299, 0.31, 0.32],  # repeated contact
            [0.29, 0.296, 0.297, 0.298, 0.302, 0.31, 0.32],  # support exceeds 500 ms
        ):
            result = recount(plan(), observations(start + [0.52, 0.63, 0.78, 0.84]))
            self.assertEqual(result["quality"]["exit_without_entry"], 1)
            self.assertEqual(movements(result), [])
        both = [0.29, 0.298, 0.302, 0.31, 0.32, 0.68, 0.69, 0.698, 0.702, 0.71]
        self.assertEqual(movements(recount(plan(), observations(both))), [])

    def test_endpoint_recovery_respects_finite_line_identity_roles_and_travel_limit(self):
        ys = [0.29, 0.298, 0.302, 0.31, 0.32, 0.52, 0.63, 0.78, 0.84]
        self.assertEqual(len(movements(recount(plan(), observations(ys, gap=200_000)))), 1)
        short = plan()
        short["gates"][0]["line"][2] = 0.4
        blind = plan()
        blind["routes"][0]["blind"] = True
        wrong = plan()
        wrong["gates"][0]["enter_direction"] = "positive_to_negative"
        extra = plan()
        extra["gates"].append(gate("C", 0.303))  # touches another gate without arming it
        jump = observations(ys)
        jump[2][3][:] = [0.62, 0.252, 0.66, 0.302]
        unconfirmed = observations(ys)
        unconfirmed[-1] = (*unconfirmed[-1][:-1], False)
        for cfg, rows in [
            (short, observations(ys)),
            (blind, observations(ys)),
            (wrong, observations(ys)),
            (extra, observations(ys)),
            (dict(plan(), max_travel_seconds=0.3), observations(ys)),
            (plan(), jump),
            (plan(), unconfirmed),
            (plan(), observations(ys, gap=200_001)),
            (plan(), observations(ys, gap=500_001)),
            (plan(), observations(ys)[:5] + observations(ys, tid=8)[5:]),
        ]:
            self.assertEqual(movements(recount(cfg, rows)), [])

    def test_both_time_limits_and_one_microsecond_beyond(self):
        (one,) = movements(recount(plan(), observations(gap=500_000)))
        length = one["exit_us"] - one["entry_us"]
        for gap, limit, reason in [
            (500_000, length, ""),
            (500_001, length + 1, "observation_gap"),
            (500_000, length - 1, "expired"),
        ]:
            result = recount(dict(plan(), max_travel_seconds=limit / 1_000_000), observations(gap=gap))
            self.assertEqual(len(movements(result)), 0 if reason else 1)
            if reason:
                self.assertEqual(result["quality"][reason], 1)
                for event in result["events"]:
                    self.assertIsInstance(event["entry_us"] or event["exit_us"], int)
                    self.assertIsInstance(event["entry_frame"] or event["exit_frame"], int)

    def test_short_identity_jump_invalidates_pending_origin(self):
        cfg = plan() | {"gates": [gate("N", 0.2), gate("S", 0.05)]}
        seq = [
            (1, 0.45, 0.12),
            (2, 0.45, 0.14),
            (3, 0.45, 0.23),
            (4, 0.45, 0.26),
            (5, 0.45, 0.29),
            (8, 0.6, 0.13),
            (9, 0.6, 0.11),
            (10, 0.6, 0.039),
            (11, 0.6, 0.029),
        ]
        out = recount(cfg, [(i, i * 50000, 1, [x - 0.01, y - 0.02, x + 0.01, y], True) for i, x, y in seq])
        self.assertEqual(movements(out), [])
        self.assertEqual(out["quality"]["possible_identity_jump"], 1)

    def test_same_line_returns_require_clearance_and_distinct_occurrences(self):
        cfg = plan()
        cfg["gates"][0] = gate("N", 0.5)
        cfg["routes"].append(dict(origin="N", destination="N", turn="U-turn"))

        def simulate(points):
            rows = [(i, i * 50000, 7, [0.46, y - 0.10, 0.54, y], True) for i, y in enumerate(points, 1)]
            return recount(cfg, rows)

        wobble = simulate([0.4, 0.4] + [0.52, 0.52, 0.48, 0.48] * 3)
        self.assertEqual(movements(wobble), [])
        self.assertEqual(wobble["quality"]["return_clearance_unverified"], 3)
        clear = simulate([0.4, 0.4, 0.57, 0.58, 0.42, 0.4, 0.56, 0.57, 0.42, 0.4])
        self.assertEqual([e["ordinal"] for e in movements(clear)], [1, 2])

    def test_direction_unmapped_return_and_blind(self):
        back = observations((0.86, 0.8, 0.65, 0.6, 0.54, 0.45, 0.22, 0.2))
        self.assertEqual(recount(plan(), back)["quality"]["unmapped"], 1)
        cfg = plan()
        cfg["gates"][1]["role"] = "exit"
        self.assertEqual(recount(cfg, back)["quality"]["wrong_direction"], 1)
        cfg["routes"][0]["blind"] = True
        result = recount(cfg, observations())
        self.assertEqual(result["quality"]["blind_route"], 1)
        self.assertEqual(movements(result), [])

    def test_occurrence_keys_survive_eviction(self):
        rows = observations() + [(f + 8, t + 1_900_000, *rest) for f, t, *rest in observations()]
        result = recount(plan(), rows)
        self.assertEqual([r["ordinal"] for r in result["events"]], [1, 2, 3])
        self.assertEqual([r["ordinal"] for r in movements(result)], [1, 3])
        self.assertEqual(result["quality"]["observation_gap"], 1)

    def test_sensitivity_does_not_inflate_journeys(self):
        rows = observations((0.29, 0.29, 0.34, 0.42, 0.56, 0.63, 0.78, 0.84))
        result = recount(plan(), rows, sensitivity=True)
        self.assertEqual(result["quality"]["unstable_movements"], 1)
        self.assertTrue(movements(result)[0]["unstable"])
        baseline = recount(plan(), rows)
        self.assertEqual(baseline["events"], [dict(result["events"][0], unstable=False)])
        added = recount(
            plan(), observations((0.301, 0.301, 0.34, 0.42, 0.56, 0.63, 0.78, 0.84)), sensitivity=True
        )
        self.assertEqual(movements(added), [])
        self.assertEqual(added["quality"]["sensitivity_only"], 1)


class TmcGeometryTests(unittest.TestCase):
    def test_non_affine_perspective_preserves_image_path(self):
        quad = [[0.3, 0.1], [0.7, 0.1], [0.9, 0.9], [0.1, 0.9]]
        view = GroundPlane(quad)
        for src, tgt in zip(quad, [(0.1, 0.1), (0.9, 0.1), (0.9, 0.9), (0.1, 0.9)]):
            self.assertAlmostEqual(view.point(*src)[0], tgt[0])
            self.assertAlmostEqual(view.point(*src)[1], tgt[1])
        cfg = plan()
        for gate_config in cfg["gates"]:
            gate_config["line"][0] = 0.3
            gate_config["line"][2] = 0.7
        (trip,) = movements(recount(cfg, observations()))
        (rectified,) = movements(recount(dict(cfg, perspective=quad), observations()))
        self.assertEqual(trip["path"], rectified["path"])
        self.assertNotEqual(trip["entry_us"], rectified["entry_us"])
        self.assertEqual(trip["entry_frame"], rectified["entry_frame"])

    def test_perspective_horizon_does_not_bridge(self):
        cfg = plan()
        cfg["perspective"] = [[0.4, 0.2], [0.6, 0.2], [0.8, 0.8], [0.2, 0.8]]
        for g in cfg["gates"]:
            g["line"][0] = 0.44
            g["line"][2] = 0.56
        out = recount(cfg, observations((0.2, 0.25, 0.35, 0.42, 0.07, 0.55, 0.6, 0.8, 0.85)))
        self.assertEqual(out["quality"]["outside_projection"], 1)
        self.assertEqual(movements(out), [])
        self.assertEqual(out["quality"]["entry_without_exit"], 1)

    def test_projection_invalid_or_gate_outside(self):
        for quad in [
            [[0, 0], [1, 1], [0, 1], [1, 0]],
            [[0, 0], [0, 1], [1, 1], [1, 0]],
            [[0.3, 0.1], [0.7, 0.1], [0.7, 0.9], [0.3, 0.9]],
            [[0, 0], [1, 0.1], [1, 1], [2, 1]],
            [],
            True,
        ]:
            with self.assertRaises(ValueError):
                validate_plan(dict(plan(), perspective=quad))

    def test_suggestions_require_support_and_do_not_change_plan(self):
        cfg = plan()
        frozen = deepcopy(cfg)
        self.assertEqual(suggest(observations()), [])
        self.assertEqual(suggest(observations([0.3] * 12)), [])
        ys = [0.1 + i * 0.025 for i in range(33)]
        rows = [x for seq in zip(*(observations(ys, tid=k) for k in (7, 8, 9))) for x in seq]
        gates = suggest(rows)
        self.assertEqual(sorted(g["role"] for g in gates), ["entry", "exit"])
        self.assertFalse(overlap(gates[0]["line"], gates[1]["line"]))
        result = recount(cfg, rows, sensitivity=True)
        self.assertEqual(result["suggestions"], gates)
        self.assertEqual(cfg, frozen)
        by_role = {g["role"]: g["name"] for g in gates}
        routes = [dict(origin=by_role["entry"], destination=by_role["exit"], turn="Through")]
        self.assertEqual(len(movements(recount(dict(cfg, gates=gates, routes=routes), rows))), 3)

    def test_long_queue_retains_only_sampled_display_path(self):
        points = [0.2, 0.23, 0.36, 0.43] + [0.52] * 1500 + [0.61, 0.67, 0.75, 0.84]
        out = recount(dict(plan(), max_travel_seconds=200), observations(points))
        (one,) = movements(out)
        self.assertLessEqual(len(one["path"]), 32)
        self.assertEqual(one["path"][0], [0.5, 0.2])
        self.assertEqual(one["path"][-1], [0.5, 0.84])


if __name__ == "__main__":
    unittest.main()
