"""Pure arithmetic/continuity checks: no camera, model, service or database."""
import copy
import math
import unittest

from study_tools.speed_tracker import SpeedTracker, validate_calibration


def calibration(**changes):
    value = {"id": "test-section", "version": 1, "distance_m": 10,
             "gate_a": {"start": [0.1, 0.3], "end": [0.9, 0.3]},
             "gate_b": {"start": [0.1, 0.7], "end": [0.9, 0.7]},
             "max_gap_s": 1.1, "max_traversal_s": 20}
    value.update(changes)
    return value


def box(y, **changes):
    row = {"track_id": "track-1", "label": "car", "box": [0.45, max(0, y-0.05), 0.55, y],
           "observed": True, "confirmed": True}
    row.update(changes)
    return row


class EngineTests(unittest.TestCase):
    def test_gate_endpoints_are_excluded_from_completed_traversals(self):
        for x in (.25,.75):
            engine=SpeedTracker(calibration(gate_a=[[.25,.3],[.75,.3]],gate_b=[[.25,.7],[.75,.7]]))
            records=[]
            for frame,y in enumerate((.2,.4,.6,.8),1):
                records+=self.frame(engine,frame,rows=[box(y,box=[x-.05,y-.05,x+.05,y])])['measurements']
            self.assertEqual(records,[],f'Endpoint {x} must not count as a finite gate interior')

    def frame(self, engine, frame, y=None, *, pts=None, epoch="epoch-1", rows=None, **changes):
        args = {"camera_id": "camera-1", "session_id": "session-1", "frame_id": frame,
                "source_time": {"epoch": epoch, "pts": pts if pts is not None else (frame-1)*1000,
                                "time_base_num": 1, "time_base_den": 1000},
                "boxes": rows if rows is not None else ([] if y is None else [box(y)])}
        args.update(changes)
        return engine.observe_frame(**args)

    def traverse(self, engine, points=(0.2, 0.4, 0.6, 0.8)):
        results = [self.frame(engine, i, y) for i, y in enumerate(points, 1)]
        return [m for r in results for m in r["measurements"]], results

    def test_known_section_speed_and_brackets(self):
        records, _ = self.traverse(SpeedTracker(calibration()))
        self.assertEqual(len(records), 1)
        row = records[0]
        self.assertAlmostEqual(row["elapsed_seconds"], 2)
        self.assertAlmostEqual(row["speed_kmh"], 18)
        self.assertEqual(row["direction"], "a_to_b")
        self.assertAlmostEqual(row["timing_bounds"]["speed_min_kmh"], 12)
        self.assertAlmostEqual(row["timing_bounds"]["speed_max_kmh"], 36)
        self.assertEqual(row["crossings"][0]["before"]["frame_id"], 1)
        self.assertEqual(row["crossings"][1]["after"]["source_time"]["pts"], 3000)
        self.assertFalse(row["field_accepted"])
        self.assertTrue(row["test_only"])

    def test_variable_pts_uses_source_not_frame_rate(self):
        engine = SpeedTracker(calibration(max_gap_s=10))
        records = []
        for frame, y, pts in ((1, .2, 0), (2, .4, 2000), (3, .6, 4000), (4, .8, 6000)):
            records += self.frame(engine, frame, y, pts=pts)["measurements"]
        self.assertAlmostEqual(records[0]["speed_kmh"], 9)

    def test_rational_pts_at_large_offset_does_not_lose_elapsed(self):
        engine = SpeedTracker(calibration())
        records = []
        for frame, y in enumerate((.2, .4, .6, .8), 1):
            clock = {"epoch": "epoch", "pts": 2**60+(frame-1)*1000,
                     "time_base_num": 1, "time_base_den": 1000}
            records += self.frame(engine, frame, y, source_time=clock)["measurements"]
        self.assertAlmostEqual(records[0]["speed_kmh"], 18)

    def test_return_traversals_have_distinct_ids(self):
        records, _ = self.traverse(SpeedTracker(calibration()), (.2, .4, .6, .8, .6, .4, .2))
        self.assertEqual([r["direction"] for r in records], ["a_to_b", "b_to_a"])
        self.assertNotEqual(records[0]["measurement_id"], records[1]["measurement_id"])

    def test_touch_then_return_does_not_start_stopwatch(self):
        records, _ = self.traverse(SpeedTracker(calibration()), (.2, .3, .2, .4, .6, .8))
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["crossings"][0]["before"]["frame_id"], 3)

    def test_touch_then_opposite_stable_side_counts_once(self):
        records, _ = self.traverse(SpeedTracker(calibration(max_gap_s=2.1)), (.2, .3, .4, .6, .7, .8))
        self.assertEqual(len(records), 1)

    def test_born_inside_does_not_invent_entry(self):
        records, _ = self.traverse(SpeedTracker(calibration()), (.4, .6, .8))
        self.assertFalse(records)

    def test_crossing_outside_finite_gate_is_not_entry(self):
        engine = SpeedTracker(calibration())
        for i, y in enumerate((.2, .4, .6, .8), 1):
            result = self.frame(engine, i, rows=[box(y, box=[.94, y-.05, .99, y])])
            self.assertFalse(result["measurements"])

    def test_absence_breaks_pending_and_reacquisition_cannot_bridge(self):
        engine = SpeedTracker(calibration())
        for i, y in enumerate((.2, .4, None, .6, .8), 1):
            result = self.frame(engine, i, y)
            self.assertFalse(result["measurements"])

    def test_unconfirmed_and_predicted_observations_cannot_bridge(self):
        for change in ({"confirmed": False}, {"observed": False}, {"continuous": False}):
            engine = SpeedTracker(calibration())
            self.frame(engine, 1, .2)
            self.frame(engine, 2, .4)
            self.frame(engine, 3, rows=[box(.6, **change)])
            self.assertFalse(self.frame(engine, 4, .8)["measurements"])

    def test_continuity_token_change_cannot_bridge(self):
        engine = SpeedTracker(calibration())
        for i, y in enumerate((.2, .4, .6, .8), 1):
            result = self.frame(engine, i, rows=[box(y, continuity_id="one" if i < 3 else "two")])
            self.assertFalse(result["measurements"])

    def test_missing_explicit_observed_is_rejected(self):
        engine = SpeedTracker(calibration())
        row = box(.2)
        row.pop("observed")
        result = self.frame(engine, 1, rows=[row])
        self.assertEqual(result["tracks"]["track-1"]["quality"], "unavailable")

    def test_nonvehicle_labels_are_ineligible(self):
        for label in ("person", "bicycle", "unknown"):
            engine = SpeedTracker(calibration())
            result = self.frame(engine, 1, rows=[box(.2, label=label)])
            self.assertEqual(result["diagnostics"][0]["reason"], "ineligible_vehicle_label")

    def test_large_source_gap_breaks_pending(self):
        engine = SpeedTracker(calibration())
        self.frame(engine, 1, .2)
        self.frame(engine, 2, .4)
        result = self.frame(engine, 3, .6, pts=10000)
        self.assertIn("observation_gap", [d["reason"] for d in result["diagnostics"]])
        self.assertFalse(self.frame(engine, 4, .8, pts=11000)["measurements"])

    def test_epoch_session_and_base_change_break_pending(self):
        for change in ({"epoch": "other"}, {"session_id": "other"},
                       {"source_time": {"epoch": "epoch-1", "pts": 4000,
                                        "time_base_num": 1, "time_base_den": 2000}}):
            engine = SpeedTracker(calibration())
            self.frame(engine, 1, .2)
            self.frame(engine, 2, .4)
            result = self.frame(engine, 3, .8, **change)
            self.assertFalse(result["measurements"])
            self.assertIn("source_context_changed", [d["reason"] for d in result["diagnostics"]])

    def test_invalid_or_nonmonotonic_clock_clears_pending(self):
        clocks = [None, {"epoch": "e", "pts": True, "time_base": "1/1000"},
                  {"epoch": "e", "pts": 2, "time_base": "0"},
                  {"epoch": "e", "pts": 2, "time_base_num": 1, "time_base_den": 0},
                  {"epoch": "e", "pts": 2, "time_base_num": 1, "time_base_den": 1000, "time_base": "1/90000"}]
        for clock in clocks:
            engine = SpeedTracker(calibration())
            self.frame(engine, 1, .2)
            self.frame(engine, 2, .4)
            self.assertFalse(self.frame(engine, 3, .8, source_time=clock)["measurements"])
            self.assertEqual(engine.track_count, 0)
        engine = SpeedTracker(calibration())
        self.frame(engine, 1, .2)
        self.frame(engine, 2, .4)
        self.assertFalse(self.frame(engine, 3, .8, pts=500)["measurements"])
        self.assertEqual(engine.track_count, 0)

    def test_legacy_rational_string_is_supported(self):
        engine = SpeedTracker(calibration())
        result = self.frame(engine, 1, .2, source_time={"epoch": "one", "pts": 0, "time_base": "1/1000"})
        self.assertFalse(result["diagnostics"])

    def test_duplicate_retry_exact_result_and_owned_output(self):
        engine = SpeedTracker(calibration())
        records, results = self.traverse(engine)
        retry = self.frame(engine, 4, .8)
        self.assertEqual(results[-1], retry)
        retry["measurements"][0]["speed_kmh"] = -1
        self.assertAlmostEqual(self.frame(engine, 4, .8)["measurements"][0]["speed_kmh"], 18)
        self.assertEqual(len(records), 1)

    def test_replay_id_is_deterministic_and_distance_recalculation_not_new_traversal(self):
        one, _ = self.traverse(SpeedTracker(calibration()))
        two, _ = self.traverse(SpeedTracker(calibration(distance_m=20, approved_by="somebody")))
        self.assertEqual(one[0]["measurement_id"], two[0]["measurement_id"])
        self.assertNotEqual(one[0]["payload_sha256"], two[0]["payload_sha256"])

    def test_conflicting_duplicate_frame_invalidates_state(self):
        engine = SpeedTracker(calibration())
        self.frame(engine, 1, .2)
        self.frame(engine, 2, .4)
        result = self.frame(engine, 2, .5)
        self.assertEqual(result["diagnostics"][-1]["reason"], "nonmonotonic_or_conflicting_frame")
        self.assertEqual(engine.track_count, 0)

    def test_same_gate_return_censors_attempt(self):
        records, results = self.traverse(SpeedTracker(calibration()), (.2, .4, .2, .4, .6, .8))
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["crossings"][0]["before"]["frame_id"], 3)
        self.assertIn("same_gate_return_incomplete", [d["reason"] for r in results for d in r["diagnostics"]])

    def test_two_gates_one_gap_is_ambiguous(self):
        records, results = self.traverse(SpeedTracker(calibration()), (.2, .8))
        self.assertFalse(records)
        self.assertEqual(results[-1]["diagnostics"][-1]["reason"], "two_gates_in_one_observation_gap")

    def test_timeout_does_not_complete_old_traversal(self):
        records, results = self.traverse(SpeedTracker(calibration(max_traversal_s=1)), (.2, .4, .6, .8))
        self.assertFalse(records)
        self.assertIn("traversal_timeout", [d["reason"] for r in results for d in r["diagnostics"]])

    def test_bounded_track_state_and_duplicate_ids(self):
        engine = SpeedTracker(calibration(), max_tracks=2)
        result = self.frame(engine, 1, rows=[box(.2, track_id=str(i)) for i in range(10)])
        self.assertEqual(engine.track_count, 2)
        self.assertEqual(len([d for d in result["diagnostics"] if d["reason"] == "track_capacity_eviction"]), 8)
        result = self.frame(engine, 2, rows=[box(.4), box(.6)])
        self.assertFalse(result["measurements"])
        self.assertEqual(engine.track_count, 0)

    def test_no_calibration_is_disabled(self):
        result = self.frame(SpeedTracker(), 1, .2)
        self.assertEqual(result["state"], "disabled")
        self.assertFalse(result["measurements"])

    def test_calibration_validation_and_input_ownership(self):
        for change in ({"distance_m": 0}, {"max_gap_s": None}, {"version": True},
                       {"distance_m": math.nan}, {"gate_a": [[0, .3], [.9, .3]]},
                       {"gate_a": [[.1, .3], [.1, .3]]},
                       {"gate_a": [[.1, .1], [.9, .9]], "gate_b": [[.1, .9], [.9, .1]]}):
            with self.assertRaises(ValueError):
                validate_calibration(calibration(**change))
        original = calibration()
        engine = SpeedTracker(original)
        original["gate_a"]["start"][1] = .9
        self.assertEqual(engine.calibration["gate_a"][0][1], .3)
        exposed = engine.calibration
        exposed["distance_m"] = 999
        self.assertEqual(engine.calibration["distance_m"], 10)

    def test_huge_numbers_and_malformed_gate_fail_as_value_errors(self):
        for change in ({"distance_m": 10**1000}, {"gate_a": {"start": [.1, .3]}}):
            with self.assertRaises(ValueError):
                validate_calibration(calibration(**change))
        result = self.frame(SpeedTracker(calibration()), 1,
                            rows=[box(.2, box=[0, 0, 10**1000, .2])])
        self.assertEqual(result["diagnostics"][0]["reason"], "invalid_observed_box")
        for distance in (1e308, 5e-324):
            records, results = self.traverse(SpeedTracker(calibration(distance_m=distance)))
            if records:
                self.assertTrue(math.isfinite(records[0]["speed_kmh"]))
            else:
                self.assertIn("measurement_numeric_or_duration_invalid", [d["reason"] for r in results for d in r["diagnostics"]])

    def test_reject_iou_tracking_and_invalid_boxes(self):
        engine = SpeedTracker(calibration())
        result = self.frame(engine, 1, .2, tracking={"algorithm": "iou"})
        self.assertEqual(result["diagnostics"][-1]["reason"], "motion_observations_required")
        for bad in ([.5, .5, .4, .7], [0, 0, math.nan, .7], [0, 0, 2, .7]):
            result = self.frame(engine, 1, rows=[box(.2, box=bad)])
            self.assertFalse(result["measurements"])


if __name__ == "__main__":
    unittest.main()
