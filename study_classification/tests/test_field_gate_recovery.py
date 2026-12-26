import gzip
import json
import tempfile
import unittest
from pathlib import Path
from dataclasses import replace
from unittest.mock import patch

from study_classification import field_gate_detection as detector
from study_classification import field_gate_recovery as gate
from study_classification.field_continuity import Point


LINE = [0.2, 0.6, 0.8, 0.6]


def row(x, bottom, score=0.9, label="Two-wheeler"):
    return [label, score, x - 0.02, bottom - 0.1, x + 0.02, bottom, "10" * 48]


def frames(bottoms, step=100000, x=0.5):
    return [(i + 1, i * step, [row(x, b)] if b else []) for i, b in enumerate(bottoms)]


def find(rows, fast=False):
    return [e for path in gate.trajectories(LINE, rows, fast) if (e := gate.crossing(LINE, path, fast))]


def lane(x=0.5):
    return frames([0.5, 0.53, 0.56, 0.58, 0.62, 0.64, 0.67, 0.70], x=x)


def tracked(label="LV"):
    ev = dict(track_id=7, trial=label, elapsed_us=350000, direction="negative_to_positive")
    path = [Point(us, 0.5, r[0][-2] - 0.05, 0.04, 0.1, n, tuple(r[0][2:6])) for n, us, r in lane()]
    return {"events": [ev], "policy": "previous"}, {7: path}


class GateTests(unittest.TestCase):
    def test_approach_requires_small_consistent_traffic_and_horizontal_line(self):
        old, paths = tracked()
        control = dict(events=[dict(old["events"][0], reason="original", track_id=i) for i in range(8)])
        result = dict(line=LINE)
        with patch("study_classification.field_continuity.load_paths",
                   return_value=({i: paths[7] for i in range(8)}, {}, {})):
            self.assertEqual(gate.approach_direction(result, {}, control, None), "negative_to_positive")
            self.assertIsNone(gate.approach_direction(result, {}, control, None, elevated=True))
            reversed_line = LINE[2:] + LINE[:2]
            self.assertIsNone(gate.approach_direction(dict(line=reversed_line), {}, control, None))
            for i in range(3):
                control["events"][i]["direction"] = "positive_to_negative"
            self.assertIsNone(gate.approach_direction(result, {}, control, None))

    def test_elevated_view_needs_a_car_majority_and_small_roofs(self):
        old, paths = tracked()
        events = [dict(old["events"][0], reason="original", track_id=i) for i in range(8)]
        roofs = [p._replace(w=0.08, h=0.04) for p in paths[7]]
        with patch("study_classification.field_continuity.load_paths",
                   return_value=({i: roofs for i in range(8)}, {}, {})):
            def direction():
                return gate.approach_direction(dict(line=LINE), {}, dict(events=events), None, elevated=True)

            self.assertEqual(direction(), "negative_to_positive")
            for e in events[:4]:
                e["trial"] = "MC"
            self.assertIsNone(direction())

    def test_approach_needs_corroboration_before_and_after(self):
        hit, = find(lane())
        self.assertTrue(gate.supported_approach(hit, hit.direction))
        self.assertFalse(gate.supported_approach(hit, "positive_to_negative"))
        self.assertFalse(gate.supported_approach(replace(hit, points=hit.points[:4]), hit.direction))
        hit.points[0] = replace(hit.points[0], label="LV")
        self.assertFalse(gate.supported_approach(hit, hit.direction))

    def test_repeated_and_protected_ids_keep_their_class(self):
        old, paths = tracked("UNKNOWN")
        hits = find(lane())
        self.assertEqual(gate.fuse(old, paths, hits, False, protected={7})["counts"], {"UNKNOWN": 1})
        old["events"].append(dict(old["events"][0], elapsed_us=500000))
        self.assertEqual(gate.fuse(old, paths, hits, False)["counts"], {"UNKNOWN": 2})

    def test_time_lapse_rider_only_visible_twice(self):
        rows = [(1, 0, [row(0.57, 0.56)]), (2, 32000, [row(0.46, 0.64)])]
        self.assertEqual(find(rows), [])
        (hit,) = find(rows, True)
        self.assertEqual((hit.us, hit.label, hit.direction), (16000, "MC", "negative_to_positive"))
        self.assertAlmostEqual(hit.x, 0.515)

    def test_two_motorcycles_cross_together(self):
        rows = lane()
        for _, _, boxes in rows:
            boxes.append(row(0.534, boxes[0][5]))
        hits = find(rows)
        self.assertEqual(len(hits), 2)
        old, paths = tracked("MC")
        result = gate.fuse(old, paths, hits, False)
        self.assertEqual(result["gate_counts"], {"confirmed": 1, "added": 1})
        self.assertEqual([e["track_id"] for e in result["events"]], [7, 8])

    def test_no_duplicate_queries(self):
        rows = lane()
        for _, _, boxes in rows:
            boxes.append(row(0.501, boxes[0][5] + 0.001, 0.83))
        self.assertEqual(len(find(rows)), 1)

    def test_weak_rider_and_non_motorized_proposals(self):
        for label, score in [("Bicycle", 0.97), ("Others", 0.94), ("Two-wheeler", 0.6)]:
            rows = lane()
            for _, _, boxes in rows:
                boxes[0][:2] = [label, score]
            self.assertEqual(find(rows, True), [])

    def test_fully_outside_segment_and_oversized_jump(self):
        self.assertEqual(find(lane(0.1)), [])
        rows = [(1, 0, [row(0.35, 0.54)]), (2, 33333, [row(0.52, 0.66)])]
        self.assertEqual(find(rows, True), [])

    def test_short_occlusion_uses_actual_endpoints(self):
        (e,) = find(frames([0.52, 0.54, 0.56, 0.58, None, None, 0.64, 0.66, 0.68]))
        self.assertEqual((e.a.frame, e.b.frame), (4, 7))
        self.assertEqual(e.us, 400000)
        self.assertEqual([p.frame for p in e.points], [1, 2, 3, 4, 7, 8, 9])
        self.assertFalse(find(frames([0.53, 0.54, 0.56, 0.58] + [None] * 5 + [0.64, 0.65, 0.67, 0.69])))

    def test_queue_and_jitter(self):
        self.assertFalse(find(frames([0.599, 0.601] * 24)))
        self.assertFalse(find(frames([0.52, 0.54, 0.56, 0.58, 0.59, 0.61, 0.58, 0.55, 0.54])))
        (e,) = find(frames([0.55] * 16 + [0.597] * 10 + [0.604] * 10 + [0.64] * 16))
        self.assertEqual(e.direction, "negative_to_positive")

    def test_rider_screened_by_car_keeps_measured_box(self):
        rider = row(0.52, 0.58)
        car = ["Hatchback", 0.95, 0.47, 0.55, 0.57, 0.7, "20" * 48]
        (alone,) = gate.observations(LINE, 1, 0, [rider])
        with_car = gate.observations(LINE, 1, 0, [rider, car])
        blocked = next(p for p in with_car if p.label == "MC")
        self.assertFalse(alone.screened)
        self.assertTrue(blocked.screened)
        self.assertEqual(alone.box(), blocked.box())

    def test_visible_head_continues_as_wheels_reappear(self):
        first = [
            (0.578, 0.034),
            (0.584, 0.036),
            (0.592, 0.038),
            (0.624, 0.066),
            (0.644, 0.083),
            (0.652, 0.086),
        ]
        rows = []
        for i, (y, h) in enumerate(first):
            rider = row(0.503, y, 0.84)
            rider[3] = y - h
            blocker = ["Three-wheeler", 0.95, 0.49, 0.53, 0.55, 0.71, "20" * 48]
            rows.append((i + 1, i * 100000, [rider, blocker]))
        (hit,) = find(rows)
        self.assertEqual((hit.a.frame, hit.b.frame, hit.label), (3, 4, "MC"))
        self.assertEqual(hit.a.bottom, 0.592)

    def test_both_scales_do_not_double_count(self):
        a = lane()
        combined = gate.combined(a, a, dict(bounds=[0, 0, 800, 600], dimensions=[800, 600]))
        self.assertEqual(len(find(combined)), 1)

    def test_reversed_motion_does_not_create_a_second_rider(self):
        path = [
            gate.Observation(1, 0, 0.40, 0.55, 0.07, 0.15, "MC", 0.95, bytes(48)),
            gate.Observation(2, 33000, 0.33, 0.65, 0.09, 0.18, "MC", 0.95, bytes(48)),
        ]
        self.assertIsNone(gate.distance(path, replace(path[0], frame=3, us=66000), True))

    def test_reverse_traffic(self):
        (e,) = find(frames([0.69, 0.67, 0.65, 0.62, 0.58, 0.56, 0.52]))
        self.assertEqual(e.direction, "positive_to_negative")

    def test_unknown_retained_for_competing_classes(self):
        rows = lane()
        for n, _, boxes in rows:
            boxes[0][0] = "Truck" if n <= 4 else "Van"
        (e,) = find(rows)
        self.assertEqual(e.label, "UNKNOWN")

    def test_vote_preserves_three_wheelers(self):
        rows = lane()
        for _, _, boxes in rows:
            boxes[0][0] = "Three-wheeler"
        (e,) = find(rows)
        self.assertEqual(e.label, "3W")
        self.assertEqual(gate.vote([replace(p, label="UNKNOWN") for p in e.points], False), "UNKNOWN")

    def test_only_existing_unknown_may_change(self):
        for label in ("LV", "UNKNOWN"):
            prior, paths = tracked(label)
            result = gate.fuse(prior, paths, find(lane()), False)
            self.assertEqual(len(result["events"]), 1)
            self.assertEqual(prior["events"][0]["trial"], label)
            self.assertEqual(result["events"][0]["trial"], "MC" if label == "UNKNOWN" else "LV")

    def test_shifted_timing_alone_cannot_transfer_class(self):
        control, paths = tracked("UNKNOWN")
        paths[7] = [p._replace(us=p.us + 10) for p in paths[7]]
        result = gate.fuse(control, paths, find(lane()), False)
        self.assertEqual(len(result["events"]), 1)
        self.assertEqual(result["events"][0]["trial"], "UNKNOWN")


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name) / "evidence.gz"
        self.result = dict(
            source_info=dict(dimensions=[800, 600], sha256="video"), line=LINE, session_id="A", frames=2
        )
        self.meta = dict(
            source="video",
            line=LINE,
            session="A",
            dimensions=[800, 600],
            frames=2,
            policy=detector.POLICY,
            model=gate.ASSETS[gate.CHECKPOINT][1],
            floor=detector.FLOOR,
            stride=1,
            bounds=detector.region(LINE, 800, 600),
        )
        self.rows = [self.meta, [1, 0, []], [2, 33333, []], dict(decoded=2, sampled=2)]

    def read(self, rows):
        with gzip.open(self.file, "wt") as f:
            for item in rows:
                f.write(json.dumps(item) + "\n")
        return list(gate.read_frames(self.result, self.file))

    def test_metadata_and_completeness(self):
        self.assertEqual(self.read(self.rows)[1:], self.rows[1:3])
        for changes in (
            dict(source="elsewhere"),
            dict(line=[0.1, 0.3, 0.7, 0.3]),
            dict(session="B"),
            dict(model="different"),
            dict(stride=0),
            dict(wide=True),
        ):
            with self.assertRaises(ValueError):
                self.read([dict(self.meta, **changes), *self.rows[1:]])
        for rows in (self.rows[:-1], self.rows + [{}], self.rows[:2] + [[3, 100, []]] + self.rows[3:]):
            with self.assertRaises(ValueError):
                self.read(rows)

    def test_clocks_must_agree(self):
        with gzip.open(self.file, "wt") as f:
            f.write("[0,[]]\n[30000,[]]\n")
        with self.assertRaises(ValueError):
            list(gate.synchronized(self.rows[1:3], self.file))
        with self.assertRaises(ValueError):
            list(gate.combined([[1, 0, []]], [[1, 1, []]], self.meta))

    def test_crop_restores_source_coordinates_and_drops_duplicate_query(self):
        import numpy as np

        box = (0.25, 0.2, 0.5, 0.6)
        preds = [(2, ("Two-wheeler", 0.85, box)), (2, ("Bicycle", 0.4, box)), (4, ("Van", 0.08, box))]
        image = np.zeros((100, 200, 3), dtype=np.uint8)
        (result,) = detector.encode(image, preds, [100, 50, 300, 150], [400, 200])
        self.assertEqual(result[:6], ["Two-wheeler", 0.85, 0.375, 0.35, 0.5, 0.55])
        self.assertEqual(len(result[6]), 96)

    def test_bad_line(self):
        with self.assertRaises(ValueError):
            detector.region([0.1, 0.1, 0.1, 0.9], 800, 600)
