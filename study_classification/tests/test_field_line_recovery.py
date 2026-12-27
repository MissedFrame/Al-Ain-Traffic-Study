"""Checks for targeted recovery, without requiring model weights."""

from dataclasses import replace
import gzip
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from study_classification import field_gate_detection as detector
from study_classification import field_gate_recovery as gate
from study_classification import field_line_recovery as review
from study_classification import field_line_views as aerial
from study_classification.field_continuity import Point

ROAD = [0.5, 0.35, 0.5, 0.85]
LINE = [0.2, 0.6, 0.8, 0.6]


def obs(n, x, b, label="LV", w=0.1, h=0.12):
    return gate.Observation(n, 40000 * n, x, b, w, h, label, 0.9, bytes([70] * 48))


def primary(p):
    return Point(p.us, p.x, p.bottom - p.height / 2, p.width, p.height, p.frame, tuple(p.box()))


class RiderTests(unittest.TestCase):
    def setUp(self):
        self.pre = [obs(i, 0.4, y, "MC") for i, y in enumerate((0.47, 0.51, 0.55), 1)]
        self.post = [obs(i, 0.4, y, "MC") for i, y in enumerate((0.65, 0.69, 0.73), 7)]
        self.block = [obs(5, 0.4, 0.72, "HV", 0.28, 0.3)]

    def test_requires_obstruction_during_gap(self):
        self.assertIsNone(review.rider_candidate(LINE, self.pre, self.post, []))
        self.assertIsNone(review.rider_candidate(LINE, self.pre, self.post, [replace(self.block[0], x=0.7)]))
        hit = review.rider_candidate(LINE, self.pre, self.post, self.block)
        self.assertEqual((hit.us, hit.label), (200000, "MC"))

    def test_no_extrapolation_or_crossing_beyond_line(self):
        self.assertIsNone(review.rider_candidate(LINE, self.pre, [], self.block))
        self.assertIsNone(review.rider_candidate([0.5, 0.6, 0.9, 0.6], self.pre, self.post, self.block))

    def test_one_weak_detection_needs_corroboration(self):
        self.pre[-1] = replace(self.pre[-1], score=0.34)
        after = [obs(i, 0.4, y, "MC") for i, y in enumerate((0.62, 0.67, 0.72), 4)]
        self.assertIsNotNone(review.rider_candidate(LINE, self.pre, after, []))
        self.assertIsNone(review.rider_candidate(LINE, self.pre[-2:], after[:2], []))
        after[0] = replace(after[0], texture=bytes(48))
        self.assertIsNone(review.rider_candidate(LINE, self.pre, after, []))

    def test_no_conflicting_type(self):
        self.pre[1] = replace(self.pre[1], label="3W")
        self.assertIsNone(review.rider_candidate(LINE, self.pre, self.post, self.block))

    def test_competing_fragments(self):
        with patch.object(gate, "trajectories", return_value=[self.pre, self.block, self.post, self.post]):
            self.assertEqual(review.fast_hits(LINE, []), [])

    def test_existing_event_is_not_counted_twice(self):
        e = dict(direction="negative_to_positive", elapsed_us=204000)
        with patch.object(gate, "trajectories", return_value=[self.pre, self.block, self.post]):
            self.assertEqual(len(list(review.rider_records(LINE, [], []))), 1)
            self.assertEqual(list(review.rider_records(LINE, [e], [])), [])


class RoundaboutTests(unittest.TestCase):
    def setUp(self):
        left = [obs(i, x, 0.60) for i, x in enumerate((0.43, 0.45, 0.47), 1)]
        right = [obs(i, x, 0.61) for i, x in enumerate((0.53, 0.55, 0.57), 9)]
        blocks = [obs(i, 0.5, 0.86, "HV", 0.3, 0.36) for i in (5, 6, 7)]
        self.views = {p.frame: [p] for p in left + right + blocks}
        self.paths = {7: list(map(primary, left)), 9: list(map(primary, right))}

    def records(self, events=()):
        return list(review.side_records(ROAD, self.paths, events, self.views))

    def test_opt_in_vertical_crop(self):
        self.assertEqual(detector.region(ROAD, 1000, 1000, vertical=True), (200, 110, 800, 970))
        with self.assertRaises(ValueError):
            detector.region(ROAD, 1000, 1000)
        with self.assertRaises(ValueError):
            detector.region(LINE, 1000, 1000, vertical=True)

    def test_recovery_preserves_source_ids(self):
        (record,) = self.records()
        self.assertEqual(record["source_ids"], [7, 9])
        self.assertEqual(record["screened_frames"], [5, 6, 7])
        self.assertEqual(record["label"], "LV")
        self.assertEqual(record["elapsed_us"], 240000)
        old = {"events": []}
        events, audit = review.add_records(old, self.paths, [record])
        self.assertEqual(old["events"], [])
        self.assertEqual(events[0]["track_id"], 10)
        self.assertEqual(audit[0]["action"], "added")

    def test_multiple_boxes_same_frame_do_not_prove_occlusion(self):
        del self.views[5]
        self.views[6] *= 2
        self.assertEqual(self.records(), [])

    def test_foreground_must_be_closer(self):
        self.views[6] = [replace(self.views[6][0], bottom=0.65)]
        self.assertEqual(self.records(), [])

    def test_reject_ambiguous_exit(self):
        self.paths[11] = self.paths[9]
        self.assertEqual(self.records(), [])

    def test_existing_count_and_alias(self):
        event = dict(track_id=111, direction="positive_to_negative", elapsed_us=230000)
        self.assertEqual(self.records([event]), [])
        self.assertEqual(self.records([dict(event, elapsed_us=3000000, source_id=7)]), [])

    def test_require_consistent_appearance(self):
        for n in (9, 10, 11):
            self.views[n] = [replace(self.views[n][0], texture=b"\xff" * 48)]
        self.assertEqual(self.records(), [])

    def test_conflicting_classes_keep_unknown(self):
        for n in (9, 10, 11):
            self.views[n] = [replace(self.views[n][0], label="MV")]
        self.assertEqual(self.records()[0]["label"], "UNKNOWN")

    def test_too_long_or_wrong_direction(self):
        right = self.paths[9]
        self.paths[9] = [p._replace(us=p.us + 1000000) for p in right]
        self.assertEqual(self.records(), [])
        self.paths[9] = list(reversed(right))
        self.assertEqual(self.records(), [])


class AerialTests(unittest.TestCase):
    def setUp(self):
        self.track = [obs(n, 0.5, 0.535 + 0.01 * n) for n in range(1, 13)]
        self.rows = [(p.frame, p.us, [["car", p.score, *p.box(), p.texture.hex()]]) for p in self.track]

    def test_recover_once_and_respect_original_class(self):
        paths = {3: list(map(primary, self.track))}
        e = dict(track_id=3, elapsed_us=260000, direction="negative_to_positive", trial="MV")
        events, records = review.aerial_review(
            LINE, paths, dict(policy="field_continuity_v1", events=[e]), self.rows
        )
        self.assertEqual(events, [e])
        self.assertEqual(records[0]["action"], "confirmed")
        events, records = review.aerial_review(
            LINE, paths, dict(policy="field_continuity_v1", events=[]), self.rows
        )
        self.assertEqual([v["trial"] for v in events], ["LV"])
        self.assertEqual(records[0]["action"], "added")

    def test_elevated_traffic_requires_correct_direction_and_defers_truck_size(self):
        base = dict(policy="field_continuity_v1", events=[])
        self.assertEqual(review.aerial_review(LINE, {}, base, self.rows, approach="positive_to_negative"),
                         ([], []))
        for _, _, boxes in self.rows:
            boxes[0][0] = "truck"
        events, _ = review.aerial_review(LINE, {}, base, self.rows, approach="negative_to_positive")
        self.assertEqual([e["trial"] for e in events], ["UNKNOWN"])

    def test_no_side_pairs_does_not_start_detector(self):
        control = dict(policy="field_continuity_v1", source="A", session="B", frames=8, trace="C",
                       line=ROAD, events=[], links=[], counts={})
        result = dict(source_info={"sha256": "A"}, session_id="B", frames=8, line=ROAD,
                      counter_replay={"observations_sha256": "C"})
        with patch.object(review, "load_paths", return_value=({}, {}, {})):
            out = review.review(result, {}, control, None, None, "side", detect_side=self.fail)
        self.assertEqual(out["skip_reason"], "no_side_pairs")
        self.assertEqual(out["events"], [])

    def test_existing_unknown_needs_repeated_evidence(self):
        paths = {3: list(map(primary, self.track))}
        e = dict(track_id=3, elapsed_us=260000, direction="negative_to_positive", trial="UNKNOWN")
        events, records = review.aerial_review(
            LINE, paths, dict(policy="field_continuity_v1", events=[e]), self.rows
        )
        self.assertEqual(e["trial"], "UNKNOWN")
        self.assertEqual(events[0]["trial"], "LV")
        self.assertEqual(records[0]["action"], "classified")

    def test_reject_lane_change_stalled_or_late(self):
        before = self.track[:5]
        p = before[-1]
        for x, b, dt in ((0.68, 0.64, 300000), (0.5, 0.57, 300000), (0.5, 0.62, 1100000)):
            self.assertIsNone(review.aerial_cost(before, replace(p, x=x, bottom=b, us=p.us + dt)))
        self.assertIsNone(review.roof_crossing(LINE, self.track[4:9]))
        self.assertIsNone(review.roof_crossing(LINE, [replace(p, x=0.9) for p in self.track]))

    def test_mismatched_source_and_truncated_detector_file(self):
        result = dict(
            source_info=dict(sha256="abcdef", dimensions=[1920, 1080]), session_id="clip", frames=1, line=LINE
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "aerial.gz"
            with gzip.open(path, "wt") as f:
                print(json.dumps(aerial.metadata(result)), json.dumps(self.rows[0]), sep="\n", file=f)
            with self.assertRaises(ValueError):
                list(review.aerial_rows(result, path))
            with self.assertRaisesRegex(ValueError, "Wrong overhead"):
                list(review.aerial_rows(dict(result, session_id="other"), path))

    def test_reject_wrong_review_policy(self):
        with self.assertRaisesRegex(ValueError, "Mismatched baseline"):
            review.review(dict(line=LINE), {}, dict(policy=review.POLICY), None, None, "aerial")
