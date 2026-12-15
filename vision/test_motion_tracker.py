from __future__ import annotations

from datetime import datetime, timedelta, timezone
from itertools import count, product
import json
import math
from pathlib import Path
import random
from types import SimpleNamespace
import unittest

import numpy as np
from scipy.optimize import linear_sum_assignment
from motion_tracker import MotionTracker, _INVALID_COST, _box_measurement, _intersection_over_union


T0 = datetime(2026, 11, 6, 10, 0, tzinfo=timezone.utc)


def detection(label: str, center_x: float, center_y: float = 0.5, width: float = 0.08,
              height: float = 0.12, confidence: float = 0.91) -> dict:
    return {
        "label": label,
        "confidence": confidence,
        "box": [center_x - width / 2, center_y - height / 2,
                center_x + width / 2, center_y + height / 2],
    }


def scalar_reference_costs(tracks, detection_indices, parsed, now):
    """Scalar reference, with v2's intentional recent predicted-IoU rescue.

    The baseline source snapshot retains the old last-box-only rule. Other
    scalar gates and costs remain unchanged to check vectorization separately.
    """
    costs = np.full((len(tracks), len(detection_indices)), _INVALID_COST, dtype=np.float64)
    for row, track in enumerate(tracks):
        predicted = track.state[:4]
        covariance = track.covariance[:2, :2] + np.diag([0.012**2, 0.012**2])
        inverse = np.linalg.pinv(covariance)
        age = max(0.0, (now - track.last_seen_time).total_seconds())
        last_box_measurement, _ = _box_measurement(track.box)
        for column, detection_index in enumerate(detection_indices):
            _, measurement, _, label, confidence = parsed[detection_index]
            if label != track.label:
                continue
            delta = measurement[:2] - predicted[:2]
            mahalanobis = float(delta.T @ inverse @ delta)
            recent_iou = 0.0
            recent_overlap = False
            if mahalanobis > 16.0:
                if age > 0.12:
                    continue
                recent_iou = max(_intersection_over_union(last_box_measurement, measurement),
                                 _intersection_over_union(predicted, measurement))
                recent_overlap = recent_iou >= 0.38
                if not recent_overlap:
                    continue
            pred_area = max(float(predicted[2] * predicted[3]), 1e-6)
            det_area = max(float(measurement[2] * measurement[3]), 1e-6)
            iou = _intersection_over_union(predicted, measurement)
            if track.confirmed and age > 0.25:
                x_limit = min(0.15, max(0.025, 1.25 * max(float(predicted[2]), float(measurement[2])) + 0.005 * math.sqrt(age)))
                y_limit = min(0.15, max(0.025, 1.25 * max(float(predicted[3]), float(measurement[3])) + 0.005 * math.sqrt(age)))
                if iou <= 0.0 or abs(float(delta[0])) > x_limit or abs(float(delta[1])) > y_limit:
                    continue
            size_ratio = max(pred_area, det_area) / min(pred_area, det_area)
            if size_ratio > 9.0:
                continue
            distance_cost = min(mahalanobis / 16.0, 1.0)
            size_cost = min(abs(math.log(size_ratio)) / math.log(9.0), 1.0)
            overlap_score = max(iou, recent_iou if recent_overlap else 0.0)
            costs[row, column] = 0.62 * distance_cost + 0.28 * (1.0 - overlap_score) + 0.10 * size_cost
    # V2 confidence can resolve close valid geometry costs, never rescue a pair
    # rejected by the original geometry threshold or displace a valid match.
    assignment_costs = costs.copy()
    for row in range(len(tracks)):
        for column, detection_index in enumerate(detection_indices):
            if costs[row, column] >= .9:
                assignment_costs[row, column] = _INVALID_COST
            elif parsed[detection_index][4] >= .6:
                assignment_costs[row, column] *= .8
    rows, columns = linear_sum_assignment(assignment_costs)
    matches = [
        (tracks[row], detection_indices[column])
        for row, column in zip(rows.tolist(), columns.tolist())
        if costs[row, column] < 0.9
    ]
    return costs, matches


class ScalarReferenceTracker(MotionTracker):
    """Runs the independent v2 scalar assignment against the same lifecycle code."""

    def _assign(self, tracks, detection_indices, parsed, now):
        return scalar_reference_costs(tracks, detection_indices, parsed, now)[1]


class MotionTrackerTests(unittest.TestCase):
    def setUp(self):
        self.tracker = MotionTracker(max_lost_seconds=1.5, min_hits=3)
        self.ids = count(1)

    def update(self, frame: int, seconds: float, detections: list[dict]):
        return self.tracker.update(detections, frame, T0 + timedelta(seconds=seconds), self.ids)

    def test_live_bus_truck_flicker_does_not_split_one_crossing(self):
        # Replay the alternating labels observed around the test line at
        # 110 seconds. Baseline splits the two sets of observations.
        labels = ['truck'] * 3 + ['bus', 'truck', 'bus', 'bus', 'bus', 'truck', 'truck', 'bus', 'truck']
        for enabled in [False, True]:
            tracker = MotionTracker(live_continuity=enabled)
            ids = count(1)
            observed = []
            for n, label in enumerate(labels):
                raw = detection(label, .7 + .004*n, .51 + .01*n, .15, .22)
                row, = tracker.update([raw], n, T0 + timedelta(seconds=.04*n), ids)['objects']
                self.assertEqual(row['box'], raw['box'])
                if enabled:
                    self.assertEqual(row['detector_label'], label)
                    self.assertEqual(row['label'], 'truck')
                if row['confirmed']:
                    observed.append(row['track_id'])
            self.assertEqual(set(observed), {1} if enabled else {1, 2})

    def test_live_continuity_vetoes_adjacent_and_ambiguous_pairs(self):
        for first, following in [
            ([detection('bus', .5)], [detection('truck', .5), detection('truck', .51)]),
            ([detection('truck', .5), detection('truck', .51)], [detection('bus', .5)]),
            ([detection('truck', .5)], [detection('bus', .53)]),
            ([detection('car', .5)], [detection('truck', .5)]),
            ([detection('truck', .5)], [detection('motorcycle', .5)]),
        ]:
            with self.subTest(first=first, following=following):
                self.tracker = MotionTracker(live_continuity=True)
                self.ids = count(1)
                for n in range(3):
                    self.update(n, .04*n, first)
                rows = self.update(3, .12, following)['objects']
                self.assertTrue(all(not t['confirmed'] for t in rows))
                self.assertEqual(len(rows), len(following))

    def test_live_continuity_preserves_two_neighbours_and_rejects_stale_tracks(self):
        self.tracker = MotionTracker(live_continuity=True)
        for n in range(3):
            self.update(n, .04*n, [detection('bus', .4), detection('bus', .5)])
        rows = self.update(3, .12, [detection('truck', .4), detection('truck', .5)])['objects']
        self.assertEqual([t['track_id'] for t in rows], [1, 2])
        rows = self.update(4, .25, [detection('truck', .4), detection('truck', .5)])['objects']
        self.assertEqual([t['track_id'] for t in rows], [3, 4])
        with self.assertRaises(ValueError):
            self.tracker.configure_live(False, None)

    def test_sustained_raw_label_spans_decode_gap_only_with_unambiguous_evidence(self):
        # 180 s replay frame 2840 reached the line 120.58 ms after the
        # preceding observation, following five consecutive truck detections.
        for streak, gap, reset, keep in [
                (5, .12058, None, True), (3, .20, None, True), (2, .12058, None, False),
                (5, .201, None, False), (4, .15, 'miss', False),
                (4, .15, 'bus', False), (4, .15, 'competing', False)]:
            with self.subTest(streak=streak, gap=gap, reset=reset):
                self.tracker = MotionTracker(live_continuity=True)
                self.ids = count(1)
                for n in range(3 + streak):
                    self.update(n, n*.04, [detection('bus' if n < 3 else 'truck', .65)])
                last = n*.04
                if reset in ('miss', 'bus'):
                    self.update(n+1, last+.04, [] if reset == 'miss' else [detection('bus', .65)])
                    last += .04
                boxes = [detection('truck', .65)]
                if reset == 'competing':
                    boxes.append(detection('truck', .655))
                objects = self.update(n+2, last+gap, boxes)['objects']
                self.assertEqual(any(t['track_id'] == 1 for t in objects), keep)
                if keep:
                    self.assertEqual((objects[0]['label'], objects[0]['detector_label']), ('bus', 'truck'))
                policy = self.tracker.config['bus_truck_continuity']
                self.assertEqual(policy['policy_id'], 'bus_truck_v2')

    def test_live_divider_retains_last_side_and_blocks_cross_label_bridge(self):
        for label in ('bus', 'truck'):
            for points in [(.5, 0, .5, 1), (.5, 1, .5, 0)]:
                self.tracker = MotionTracker(live_continuity=True, live_divider=points)
                self.ids = count(1)
                for n, x in enumerate([.48, .48, .48, .5]):
                    row, = self.update(n, .04*n, [detection('bus', x, width=.25)])['objects']
                    self.assertEqual(row['track_id'], 1)
                row, = self.update(4, .16, [detection(label, .515, width=.25)])['objects']
                self.assertEqual(row['track_id'], 2)
                self.assertEqual(self.tracker.config['divider']['anchor'], 'bottom_center')
        for invalid in [(.5, 0, .5, 0), (.5, 0, math.nan, .5), (True, .1, .2, .8), (1, .2, .1), (1.1, 0, .5, 1)]:
            with self.assertRaises(ValueError):
                MotionTracker(live_divider=invalid)

    def test_opt_in_recovery_is_anchored_to_recent_primary_confirmed_evidence(self):
        self.tracker = MotionTracker(recovery_min_confidence=.10)
        for frame_id in range(1, 4):
            self.update(frame_id, (frame_id - 1) * .04, [detection('car', .30)])

        for frame_id, elapsed in ((4, .12), (5, .16), (6, .20)):
            objects = self.update(frame_id, elapsed, [detection('car', .30, confidence=.14),
                                                      detection('car', .81, confidence=.20)])['objects']
            self.assertEqual([(item['track_id'], item['confidence']) for item in objects], [(1, .14)])
            self.assertTrue(objects[0]['confirmed'])
        self.assertEqual(self.update(7, .24, [detection('car', .30, confidence=.14)])['objects'], [])
        objects = self.update(8, .28, [detection('car', .30), detection('car', .81)])['objects']
        self.assertEqual([item['track_id'] for item in objects], [1, 2])

    def test_opt_in_recovery_skips_low_ambiguity_and_primary_duplicates(self):
        self.tracker = MotionTracker(recovery_min_confidence=.10)
        for frame_id in range(1, 4):
            self.update(frame_id, (frame_id - 1) * .04, [detection('car', .50), detection('car', .52)])

        objects = self.update(4, .12, [detection('car', .50), detection('car', .52, confidence=.14)])['objects']
        self.assertEqual([item['track_id'] for item in objects], [1])
        ambiguous = [detection('car', .505, confidence=.15), detection('car', .518, confidence=.16)]
        self.assertEqual(self.update(5, .16, ambiguous)['objects'], [])

    def test_opt_in_relative_center_gate_rejects_a_close_but_off_scale_identity_jump(self):
        self.tracker = MotionTracker(confirmed_relative_center_limit=.75)
        small = lambda x: detection('car', x, width=.025, height=.04)
        for frame_id in range(1, 4):
            self.update(frame_id, (frame_id - 1) * .04, [small(.50)])

        jump = self.update(4, .12, [small(.54)])['objects']
        self.assertEqual([(item['track_id'], item['confirmed']) for item in jump], [(2, False)])
        reacquired = self.update(5, .16, [small(.50)])['objects']
        self.assertEqual([(item['track_id'], item['confirmed']) for item in reacquired], [(1, True)])

    def test_opt_in_car_truck_continuity_preserves_detector_label_and_motorcycle_boundary(self):
        self.tracker = MotionTracker(confirmed_relative_center_limit=.75, car_truck_continuity=True)
        for frame_id in range(1, 4):
            self.update(frame_id, (frame_id - 1) * .04, [detection('car', .52)])

        flicker = self.update(4, .12, [detection('truck', .521)])['objects']
        self.assertEqual([(item['track_id'], item['label'], item['detector_label']) for item in flicker],
                         [(1, 'car', 'truck')])
        motorcycle = self.update(5, .16, [detection('motorcycle', .521)])['objects']
        self.assertEqual([(item['track_id'], item['label'], item['detector_label']) for item in motorcycle],
                         [(2, 'motorcycle', 'motorcycle')])

    @staticmethod
    def parsed(detections: list[dict]):
        parsed = []
        for item in detections:
            measurement, box = _box_measurement(item["box"])
            parsed.append((item, measurement, box, item["label"], item["confidence"]))
        return parsed

    def assert_same_trace(self, frames: list[tuple[float, list[dict]]]):
        optimized, scalar = MotionTracker(), ScalarReferenceTracker()
        optimized_ids, scalar_ids = count(1), count(1)
        for frame_id, (seconds, detections) in enumerate(frames, start=1):
            timestamp = T0 + timedelta(seconds=seconds)
            result = optimized.update(detections, frame_id, timestamp, optimized_ids)
            reference = scalar.update(detections, frame_id, timestamp, scalar_ids)
            self.assertEqual(result, reference, msg=f"frame {frame_id}, time={seconds}")

    def test_config_and_three_hit_confirmation_retain_first_seen(self):
        self.assertEqual(self.tracker.algorithm, "motion_v2")
        first = self.update(10, 0, [detection("person", .2, confidence=.73)])
        second = self.update(11, .1, [detection("person", .21, confidence=.74)])
        third = self.update(12, .2, [detection("person", .22, confidence=.75)])
        self.assertEqual([o["track_id"] for o in first["objects"]], [1])
        self.assertFalse(first["objects"][0]["confirmed"])
        self.assertFalse(second["objects"][0]["confirmed"])
        self.assertTrue(third["objects"][0]["confirmed"])
        self.assertEqual(third["objects"][0]["track_hits"], 3)
        self.assertEqual(third["objects"][0]["first_frame_id"], 10)
        self.assertEqual(third["objects"][0]["first_seen_at"], "2026-11-06T10:00:00Z")
        self.assertEqual(third["objects"][0]["confidence"], .75)

    def test_vectorized_costs_and_matches_equal_scalar_at_gate_boundaries(self):
        track_specs = [
            ("person", .5, .4, .6, .12, True, .0001),
            ("person", .5, .4, .6, .120001, True, .0001),
            ("car", .5, .1, .2, .25, True, .0001),
            ("bus", .5, .1, .2, .250001, True, .0001),
            ("truck", .5, .2, .3, .05, False, .0001),
        ]
        tracks = []
        for label, cx, width, height, age, confirmed, position_variance in track_specs:
            observation = detection(label, cx, width=width, height=height)
            measurement, box = _box_measurement(observation["box"])
            covariance = np.eye(8, dtype=np.float64) * .0002
            covariance[:2, :2] = np.eye(2, dtype=np.float64) * position_variance
            tracks.append(SimpleNamespace(
                label=label,
                state=np.r_[measurement, np.zeros(4, dtype=np.float64)],
                covariance=covariance,
                last_seen_time=T0 + timedelta(seconds=.30 - age),
                box=box,
                confirmed=confirmed,
            ))
        detections = [
            detection("person", .563, width=.4, height=.6),  # near Mahalanobis 16, recent IoU rescue
            detection("person", .58, width=.4, height=.6),
            detection("person", .58, width=.4, height=.6, confidence=.89),  # duplicate candidate
            detection("car", .5, width=.3, height=.6),  # exact area ratio 9
            detection("car", .5, width=.3001, height=.6),  # just over size-ratio gate
            detection("bicycle", .5, width=.2, height=.3),  # label mismatch
            detection("bus", .55, width=.1, height=.2),
            detection("truck", .5, width=.2, height=.3),
        ]
        parsed = self.parsed(detections)
        indices = list(range(len(parsed)))
        tracker = MotionTracker()
        now = T0 + timedelta(seconds=.30)
        scalar_costs, scalar_matches = scalar_reference_costs(
            tracks, indices, parsed, now
        )
        vector_costs = tracker._pairwise_cost_matrix(
            tracks, indices, parsed, now
        )
        np.testing.assert_allclose(vector_costs, scalar_costs, rtol=1e-13, atol=1e-13)
        vector_matches = tracker._assign(tracks, indices, parsed, now)
        self.assertEqual(
            [(track.label, indices.index(index)) for track, index in vector_matches],
            [(track.label, indices.index(index)) for track, index in scalar_matches],
        )

    def test_seeded_random_labeled_trace_matches_scalar_ids_and_lifecycle(self):
        rng = random.Random(14922)
        active = []
        frames = []
        for frame in range(120):
            detections = []
            next_active = []
            for label, cx, cy, width, height in active:
                if rng.random() < .18:
                    next_active.append((label, cx, cy, width, height))
                    continue
                cx = min(.97 - width / 2, max(width / 2, cx + rng.uniform(-.018, .018)))
                cy = min(.97 - height / 2, max(height / 2, cy + rng.uniform(-.012, .012)))
                detections.append(detection(label, cx, cy, width, height, rng.uniform(.29, .99)))
                next_active.append((label, cx, cy, width, height))
            for _ in range(rng.randrange(0, 4)):
                label = rng.choice(sorted({"person", "bicycle", "car", "motorcycle", "bus", "truck"}))
                width, height = rng.uniform(.025, .11), rng.uniform(.035, .17)
                cx = rng.uniform(width / 2, 1 - width / 2)
                cy = rng.uniform(height / 2, 1 - height / 2)
                detections.append(detection(label, cx, cy, width, height, rng.uniform(.29, .99)))
                next_active.append((label, cx, cy, width, height))
            rng.shuffle(detections)
            active = next_active
            frames.append((frame / 30, detections))
        self.assert_same_trace(frames)

    def test_crossing_occlusion_duplicate_and_new_entrant_traces_match_scalar(self):
        frames = [
            (0.00, [detection("person", .2, width=.06), detection("person", .8, width=.06)]),
            (.10, [detection("person", .66, width=.06), detection("person", .34, width=.06)]),
            (.20, [detection("person", .51, width=.06), detection("person", .49, width=.06)]),
            (.30, [detection("person", .35, width=.06), detection("person", .65, width=.06)]),
            (.40, [detection("person", .37, width=.06), detection("person", .63, width=.06),
                   detection("car", .22)]),
            (.50, [detection("person", .39, width=.06), detection("person", .61, width=.06)]),
            (1.20, [detection("person", .41, width=.06), detection("person", .59, width=.06),
                    detection("car", .75)]),
            (1.30, [detection("person", .43, width=.06), detection("person", .57, width=.06),
                    detection("car", .76)]),
        ]
        self.assert_same_trace(frames)

    def test_dense_20_100_300_grid_assignments_match_scalar(self):
        for object_count in (20, 100, 300):
            columns = 20
            rows = (object_count + columns - 1) // columns
            detections = []
            for index in range(object_count):
                column, row = index % columns, index // columns
                cx = .025 + column * .05
                cy = .04 + (row + .5) * (.92 / rows)
                width, height = .022, min(.032, .8 * (.92 / rows))
                detections.append(detection("person", cx, cy, width, height, .91))
            optimized, scalar = MotionTracker(), ScalarReferenceTracker()
            optimized_ids, scalar_ids = count(1), count(1)
            for frame_id in range(1, 5):
                timestamp = T0 + timedelta(seconds=(frame_id - 1) / 30)
                result = optimized.update(detections, frame_id, timestamp, optimized_ids)
                reference = scalar.update(detections, frame_id, timestamp, scalar_ids)
                self.assertEqual(result, reference, msg=f"objects={object_count}, frame={frame_id}")
                self.assertEqual(len({obj["track_id"] for obj in result["objects"]}), object_count)

    def test_motion_reacquires_fast_box_with_zero_iou(self):
        first = self.update(1, 0, [detection("person", .2)])
        moved = self.update(2, .1, [detection("person", .32)])
        self.assertEqual(first["objects"][0]["track_id"], 1)
        self.assertEqual(moved["objects"][0]["track_id"], 1)
        self.assertEqual(moved["objects"][0]["box"], detection("person", .32)["box"])

    def test_recent_strong_last_box_overlap_recovers_boundary_jitter(self):
        tracker = MotionTracker()
        ids = count(1)
        first = detection("person", .2, width=.25, height=.4)
        jittered = detection("person", .31, width=.25, height=.4)
        initial = tracker.update([first], 1, T0, ids)
        recovered = tracker.update([jittered], 2, T0 + timedelta(seconds=.033), ids)
        self.assertEqual(initial["objects"][0]["track_id"], 1)
        self.assertEqual(recovered["objects"][0]["track_id"], 1)
        self.assertEqual(recovered["objects"][0]["box"], jittered["box"])
        self.assertEqual(tracker.config["recent_overlap_iou"], .38)
        self.assertEqual(tracker.config["recent_overlap_seconds"], .12)

    def test_last_box_overlap_fallback_is_not_used_after_recent_window(self):
        tracker = MotionTracker()
        ids = count(1)
        same = detection("person", .2, width=.25, height=.4)
        for frame in range(1, 11):
            tracker.update([same], frame, T0 + timedelta(seconds=(frame - 1) * .03), ids)
        # .13s since the last real observation is outside the overlap fallback.
        jittered = detection("person", .31, width=.25, height=.4)
        result = tracker.update([jittered], 11, T0 + timedelta(seconds=.40), ids)
        self.assertEqual(result["objects"][0]["track_id"], 2)

    def test_same_lane_crossing_keeps_identity_when_detection_order_changes(self):
        first = self.update(1, 0, [
            detection("person", .2, width=.05), detection("person", .8, width=.05),
        ])
        id_a, id_b = [item["track_id"] for item in first["objects"]]
        self.update(2, .1, [
            detection("person", .66, width=.05), detection("person", .34, width=.05),
        ])
        self.update(3, .2, [
            detection("person", .51, width=.05), detection("person", .49, width=.05),
        ])
        crossed = self.update(4, .3, [
            detection("person", .35, width=.05), detection("person", .65, width=.05),
        ])
        by_x = {round((item["box"][0] + item["box"][2]) / 2, 2): item["track_id"] for item in crossed["objects"]}
        self.assertEqual(by_x[.65], id_a)
        self.assertEqual(by_x[.35], id_b)

    def test_exact_full_overlap_keeps_separate_track_ids_but_is_ambiguous(self):
        first = self.update(1, 0, [
            detection("person", .2, width=.08), detection("person", .8, width=.08),
        ])
        ids = {item["track_id"] for item in first["objects"]}
        self.update(2, .1, [
            detection("person", .34, width=.08), detection("person", .66, width=.08),
        ])
        self.update(3, .2, [
            detection("person", .5, width=.08), detection("person", .5, width=.08),
        ])
        separated = self.update(4, .3, [
            detection("person", .36, width=.08), detection("person", .64, width=.08),
        ])
        # Motion can preserve two identities through an ambiguous image, but it
        # cannot prove which identical detection belonged to which person.
        self.assertEqual({item["track_id"] for item in separated["objects"]}, ids)
        self.assertEqual(len(separated["objects"]), 2)

    def test_short_occlusion_reuses_confirmed_id_but_emits_no_prediction(self):
        self.update(1, 0, [detection("car", .3)])
        self.update(2, .1, [detection("car", .31)])
        self.update(3, .2, [detection("car", .32)])
        missing = self.update(4, .3, [])
        resumed = self.update(5, .45, [detection("car", .35)])
        self.assertEqual(missing["objects"], [])
        self.assertEqual(missing["ended_ids"], [])
        self.assertEqual(resumed["objects"][0]["track_id"], 1)
        self.assertTrue(resumed["objects"][0]["confirmed"])

    def test_expiry_ends_id_and_reappearance_allocates_a_new_id(self):
        for frame, seconds in ((1, 0), (2, .1), (3, .2)):
            self.update(frame, seconds, [detection("car", .25)])
        expired = self.update(4, 1.8, [])
        self.assertEqual(expired["ended_ids"], [1])
        new = self.update(5, 1.9, [detection("car", .25)])
        self.assertEqual(new["objects"][0]["track_id"], 2)

    def test_far_detection_gets_new_id_without_reusing_lost_track(self):
        first = self.update(1, 0, [detection("person", .15)])
        self.update(2, .1, [detection("person", .16)])
        self.update(3, .2, [detection("person", .17)])
        far = self.update(4, .3, [detection("person", .85)])
        self.assertEqual(first["objects"][0]["track_id"], 1)
        self.assertEqual(far["objects"][0]["track_id"], 2)
        self.assertEqual(far["ended_ids"], [])

    def test_far_same_size_entrant_after_long_gap_does_not_inherit_lost_id(self):
        for frame, seconds in ((1, 0), (2, .1), (3, .2)):
            self.update(frame, seconds, [detection("person", .2)])
        self.update(4, 1.25, [])  # 1.05 s absent, still within 1.5 s retention
        new_entrant = self.update(5, 1.3, [detection("person", .7)])
        self.assertEqual(new_entrant["objects"][0]["track_id"], 2)
        self.assertEqual(new_entrant["ended_ids"], [])

    def test_nearby_same_size_entrants_after_long_gap_get_new_ids(self):
        for offset in (.12, .15, .18):
            tracker = MotionTracker()
            ids = count(1)
            for frame, seconds in ((1, 0), (2, .05), (3, .10)):
                tracker.update([detection("person", .25)], frame,
                               T0 + timedelta(seconds=seconds), ids)
            tracker.update([], 4, T0 + timedelta(seconds=1.14), ids)
            result = tracker.update([detection("person", .25 + offset)], 5,
                                    T0 + timedelta(seconds=1.19), ids)
            self.assertEqual(result["objects"][0]["track_id"], 2, msg=f"offset={offset}")

    def test_warmed_fast_constant_velocity_track_reacquires_after_point_six_seconds(self):
        tracker = MotionTracker()
        ids = count(1)
        width, height = .06, .12
        last = None
        # 9 analyzed observations establish motion before a 0.6s occlusion.
        for index in range(9):
            center = .1 + .025 * index
            last = tracker.update(
                [detection("person", center, width=width, height=height)],
                index + 1,
                T0 + timedelta(seconds=index / 30),
                ids,
            )
        self.assertEqual(last["objects"][0]["track_id"], 1)
        returned = tracker.update(
            [detection("person", .1 + .025 * 26, width=width, height=height)],
            27,
            T0 + timedelta(seconds=26 / 30),
            ids,
        )
        self.assertEqual(returned["objects"][0]["track_id"], 1)
        self.assertTrue(returned["objects"][0]["confirmed"])

    def test_label_mismatch_never_reuses_identity(self):
        self.update(1, 0, [detection("person", .4)])
        self.update(2, .1, [detection("person", .4)])
        self.update(3, .2, [detection("person", .4)])
        changed = self.update(4, .3, [detection("bicycle", .4)])
        self.assertEqual(changed["objects"][0]["track_id"], 2)
        self.assertEqual(changed["objects"][0]["label"], "bicycle")

    def test_timestamp_rollback_does_not_reverse_prediction_or_expire_track(self):
        self.update(1, 1, [detection("bus", .4)])
        self.update(2, 1.1, [detection("bus", .41)])
        self.update(3, 1.2, [detection("bus", .42)])
        rolled_back = self.tracker.update([detection("bus", .43)], 4, T0, self.ids)
        self.assertEqual(rolled_back["objects"][0]["track_id"], 1)
        self.assertEqual(rolled_back["ended_ids"], [])
        self.assertEqual(
            datetime.fromisoformat(rolled_back["timestamp"].replace("Z", "+00:00")),
            T0 + timedelta(seconds=1.2),
        )

    def test_effective_timestamp_keeps_existing_and_new_first_seen_in_frame_order(self):
        self.update(1, 1.0, [detection("person", .2)])
        self.update(2, 1.1, [detection("person", .21)])
        rolled_back = self.tracker.update(
            [detection("person", .22), detection("car", .8)],
            3,
            T0 + timedelta(seconds=.5),
            self.ids,
        )
        effective = datetime.fromisoformat(rolled_back["timestamp"].replace("Z", "+00:00"))
        self.assertEqual(effective, T0 + timedelta(seconds=1.1))
        self.assertEqual({item["label"] for item in rolled_back["objects"]}, {"person", "car"})
        for item in rolled_back["objects"]:
            first_seen = datetime.fromisoformat(item["first_seen_at"].replace("Z", "+00:00"))
            self.assertLessEqual(first_seen, effective)

    def test_new_session_has_independent_tracker_state(self):
        self.update(1, 0, [detection("truck", .5)])
        new_session = MotionTracker()
        result = new_session.update([detection("truck", .5)], 1, T0, count(1))
        self.assertEqual(result["objects"][0]["track_id"], 1)
        self.assertEqual(result["objects"][0]["track_hits"], 1)

    def test_capacity_is_bounded_and_does_not_recycle_ids(self):
        tracker = MotionTracker(min_hits=1)
        tracker.max_tracks = 2
        ids = count(1)
        items = [detection("car", .15), detection("car", .5), detection("car", .85)]
        result = tracker.update(items, 1, T0, ids)
        self.assertEqual(len(result["objects"]), 2)
        self.assertEqual([item["track_id"] for item in result["objects"]], [1, 2])
        next_frame = tracker.update([items[1]], 2, T0 + timedelta(seconds=.1), ids)
        self.assertEqual(next_frame["objects"][0]["track_id"], 2)

    def test_rejects_unknown_classes_and_invalid_boxes(self):
        with self.assertRaises(ValueError):
            self.update(1, 0, [detection("animal", .5)])
        with self.assertRaises(ValueError):
            self.update(1, 0, [{"label": "car", "confidence": .9, "box": [0, 0, 2, 1]}])
        with self.assertRaises(ValueError):
            self.update(1, 0, [{"label": "car", "confidence": .9, "box": [.5, .2, .5, .8]}])

    def test_duplicate_and_out_of_order_frame_ids_are_rejected_without_state_change(self):
        self.update(1, 0, [detection("car", .3)])
        with self.assertRaises(ValueError):
            self.update(1, .1, [detection("car", .31)])
        with self.assertRaises(ValueError):
            self.update(0, .2, [detection("car", .32)])
        valid = self.update(2, .1, [detection("car", .31)])
        self.assertEqual(valid["objects"][0]["track_id"], 1)

    def test_existing_confidence_floor_is_preserved(self):
        result = self.update(1, 0, [detection("person", .3, confidence=.26)])
        self.assertEqual(result["objects"], [])
        self.assertEqual(self.tracker.config["min_confidence"], .27)


class IdentityContinuityRegressions(unittest.TestCase):
    def test_synthetic_shape_outlier_keeps_main_person_identity(self):
        # Synthetic, rounded observations. After a narrow outlier and two
        # empty frames the main box overlaps the last box by only 0.24 IoU.
        # The prediction still clears the 0.38 rescue gate. A last-box-only
        # tracker splits this trajectory on frame 24.
        def person(left, right):
            return {'label': 'person', 'confidence': .91, 'box': [left, .20, right, .80]}

        for reverse_order in (False, True):
            with self.subTest(reverse_order=reverse_order):
                tracker, ids = MotionTracker(), count(1)
                history = [[person(.29, .71)] for _ in range(20)]
                history.extend([[person(.50, .80)], [], []])
                for _ in range(3):
                    pair = [person(.01, .16), person(.22, .64)]
                    history.append(pair[::-1] if reverse_order else pair)
                for number, observations in enumerate(history, 1):
                    result = tracker.update(observations, number, T0 + timedelta(seconds=number / 30), ids)
                    objects = result['objects']
                    self.assertCountEqual(
                        [(o['label'], o['confidence'], o['box']) for o in objects],
                        [(o['label'], o['confidence'], o['box']) for o in observations],
                        msg=f'observation fidelity at {number}')
                    if number <= 21:
                        self.assertEqual(objects[0]['track_id'], 1)
                    elif number >= 24:
                        edge, main = sorted(objects, key=lambda o: o['box'][0])
                        self.assertEqual(main['track_id'], 1, msg=f'main trajectory at {number}')
                        self.assertEqual(main['track_hits'], number - 2)
                        self.assertEqual(edge['track_id'], 2)
                self.assertTrue(edge['confirmed'])

    def test_saved_rounded_shape_outlier_keeps_main_person_identity(self):
        # Preserve the full preceding observation/time history, including empty
        # updates: a shortened prefix changes Kalman state and is not an exact
        # replay of this failure. No prior IDs or tracker state are input.
        fixture_path = (Path(__file__).resolve().parents[1] / 'output' / 'vision' /
                        'tracking-fix-2026-11-09' / 'unit' / 'main-continuity-prefix-fixture.json')
        if not fixture_path.exists():
            self.skipTest('Optional historical USB observation prefix is not distributed')
        rows = json.loads(fixture_path.read_text(encoding='utf-8-sig'))['frames']
        self.assertTrue({3224, 3227}.issubset(row['frame_id'] for row in rows),
                        'Historical replay must include both transition frames')
        tracker, ids = MotionTracker(), count(1)
        main_identity = None
        for row in rows:
            number = row['frame_id']
            detections = row['observations']
            timestamp = datetime.fromisoformat(row['timestamp'].replace('Z', '+00:00'))
            result = tracker.update(detections, number, timestamp, ids)
            self.assertEqual(sorted((item['label'], item['confidence'], item['box']) for item in result['objects']),
                             sorted((item['label'], item['confidence'], item['box']) for item in detections),
                             msg=f'observation fidelity at {number}')
            if main_identity is None and result['objects']:
                main_identity = result['objects'][0]['track_id']
            if number in (3224, 3227):
                main_box = detections[-1]['box']
                main = next(item for item in result['objects'] if item['box'] == main_box)
                self.assertEqual(main['track_id'], main_identity, msg=f'main trajectory at {number}')

    def test_stronger_new_entrant_does_not_steal_a_closer_observed_persons_id(self):
        for offset, reverse_order in product((.001, .005, .01, .02, .03, .05), (False, True)):
            with self.subTest(offset=offset, reverse_order=reverse_order):
                tracker, ids = MotionTracker(), count(1)
                for number in range(1, 5):
                    tracker.update([detection('person', .4, width=.16)], number,
                                   T0 + timedelta(seconds=(number - 1) / 30), ids)
                original = detection('person', .4, width=.16, confidence=.4)
                entrant = detection('person', .4 + offset, width=.16, confidence=.95)
                observations = [original, entrant]
                if reverse_order:
                    observations.reverse()
                result = tracker.update(observations, 5, T0 + timedelta(seconds=4 / 30), ids)
                by_box = {tuple(item['box']): item for item in result['objects']}
                self.assertEqual(len(by_box), 2)
                self.assertEqual(by_box[tuple(original['box'])]['track_id'], 1)
                self.assertNotEqual(by_box[tuple(entrant['box'])]['track_id'], 1)

    def test_confidence_discount_cannot_rescue_a_rejected_geometry_pair(self):
        tracker, ids = MotionTracker(min_hits=1), count(1)
        first = detection('person', .5, width=.01, height=.1)
        tracker.update([first], 1, T0, ids)
        # Initial position variance .01**2 plus observation variance .012**2
        # gives Mahalanobis 15.992. Zero IoU plus a 1.01 area ratio puts the
        # original geometry cost just above .9; confidence must not rescue it.
        offset = math.sqrt((.01**2 + .012**2) * 15.992)
        unrelated = detection('person', .5 + offset, width=.0101, height=.1, confidence=.99)
        result = tracker.update([unrelated], 2, T0, ids)
        self.assertEqual(result['objects'][0]['track_id'], 2)
        self.assertEqual(result['objects'][0]['track_hits'], 1)

    def test_distinct_nearly_overlapping_births_survive_order_and_confidence_changes(self):
        for label in ('person', 'car'):
            for confidences in ((.91, .4), (.4, .91)):
                with self.subTest(label=label, confidences=confidences):
                    tracker, ids = MotionTracker(), count(1)
                    first = detection(label, .4, width=.2, confidence=confidences[0])
                    second = detection(label, .405, width=.2, confidence=confidences[1])
                    born = tracker.update([first, second], 1, T0, ids)
                    expected = {tuple(item['box']): item['track_id'] for item in born['objects']}
                    self.assertEqual(len(expected), 2)
                    for number in range(2, 5):
                        result = tracker.update([second, first], number,
                                                T0 + timedelta(seconds=(number - 1) / 30), ids)
                        self.assertEqual({tuple(item['box']): item['track_id']
                                          for item in result['objects']}, expected)
                    self.assertTrue(all(item['confirmed'] for item in result['objects']))

    def test_exact_duplicate_birth_keeps_strongest_observation_without_erasing_known_tracks(self):
        for label in ('person', 'car'):
            with self.subTest(label=label):
                tracker, ids = MotionTracker(), count(1)
                weak = detection(label, .4, width=.16, confidence=.4)
                strong = detection(label, .4, width=.16, confidence=.9)
                born = tracker.update([weak, strong], 1, T0, ids)
                self.assertEqual(len(born['objects']), 1)
                self.assertEqual(born['objects'][0]['confidence'], .9)
                self.assertEqual(born['objects'][0]['box'], strong['box'])

        tracker, ids = MotionTracker(), count(1)
        for number in range(1, 4):
            result = tracker.update([detection('person', .4), detection('person', .46)],
                                    number, T0 + timedelta(seconds=(number - 1) / 30), ids)
        identities = {item['track_id'] for item in result['objects']}
        overlap = tracker.update([detection('person', .43, confidence=.9),
                                  detection('person', .43, confidence=.4)],
                                 4, T0 + timedelta(seconds=.1), ids)
        self.assertEqual({item['track_id'] for item in overlap['objects']}, identities)
        self.assertEqual(len(overlap['objects']), 2)

    def test_low_overlap_edge_entrant_keeps_a_separate_identity(self):
        tracker, ids = MotionTracker(), count(1)
        central = {'label': 'person', 'confidence': .9,
                   'box': [.270, .270, .722, .992]}
        edge = {'label': 'person', 'confidence': .54155,
                'box': [.001054, .012695, .332631, .981496]}
        for number in range(1, 5):
            tracker.update([central], number, T0 + timedelta(seconds=(number - 1) / 30), ids)
        for number in range(5, 10):
            result = tracker.update([edge, central], number,
                                    T0 + timedelta(seconds=(number - 1) / 30), ids)
            by_box = {tuple(item['box']): item for item in result['objects']}
            self.assertEqual(len(by_box), 2)
            self.assertEqual(by_box[tuple(central['box'])]['track_id'], 1)
            self.assertEqual(by_box[tuple(edge['box'])]['track_id'], 2)
        self.assertTrue(by_box[tuple(edge['box'])]['confirmed'])

    def test_motion_supported_return_after_disjoint_last_box_keeps_identity(self):
        for gap_frames in (10, 24, 39):
            with self.subTest(gap_seconds=gap_frames / 30):
                tracker, ids = MotionTracker(), count(1)
                for index in range(10):
                    tracker.update([detection('person', .2 + .005 * index, width=.04)],
                                   index + 1, T0 + timedelta(seconds=index / 30), ids)
                index = 9 + gap_frames
                result = tracker.update([detection('person', .2 + .005 * index, width=.04)],
                                        index + 1, T0 + timedelta(seconds=index / 30), ids)
                self.assertEqual(result['objects'][0]['track_id'], 1)
                self.assertEqual(result['ended_ids'], [])

    def test_new_person_at_old_position_does_not_inherit_a_moving_lost_identity(self):
        tracker, ids = MotionTracker(), count(1)
        for index in range(10):
            tracker.update([detection('person', .2 + .005 * index, width=.04)],
                           index + 1, T0 + timedelta(seconds=index / 30), ids)
        entrant = tracker.update([detection('person', .245, width=.04)], 49,
                                 T0 + timedelta(seconds=48 / 30), ids)
        self.assertEqual(entrant['objects'][0]['track_id'], 2)
        self.assertEqual(entrant['ended_ids'], [])

    def test_low_confidence_observation_continues_track_without_becoming_a_birth_cutoff(self):
        tracker, ids = MotionTracker(), count(1)
        for number in range(1, 4):
            tracker.update([detection('car', .4)], number,
                           T0 + timedelta(seconds=(number - 1) / 30), ids)
        weak = tracker.update([detection('car', .4, confidence=.27)], 4,
                              T0 + timedelta(seconds=.1), ids)
        self.assertEqual(weak['objects'][0]['track_id'], 1)
        self.assertEqual(weak['objects'][0]['confidence'], .27)
        missing = tracker.update([detection('car', .4, confidence=.26)], 5,
                                 T0 + timedelta(seconds=.13), ids)
        self.assertEqual(missing['objects'], [])
        returned = tracker.update([detection('car', .4, confidence=.4)], 6,
                                  T0 + timedelta(seconds=.16), ids)
        self.assertEqual(returned['objects'][0]['track_id'], 1)

    def test_distinct_vehicle_crossing_preserves_identity_with_confidence_order_swaps(self):
        for label in ('person', 'car'):
            tracker, ids = MotionTracker(), count(1)
            expected = None
            for number, (left, right) in enumerate(((.2, .8), (.34, .66), (.49, .51), (.65, .35)), 1):
                a = detection(label, left, width=.05, confidence=.9 if number % 2 else .4)
                b = detection(label, right, width=.05, confidence=.4 if number % 2 else .9)
                observations = [b, a] if number % 2 else [a, b]
                result = tracker.update(observations, number,
                                        T0 + timedelta(seconds=(number - 1) / 10), ids)
                by_box = {tuple(item['box']): item['track_id'] for item in result['objects']}
                if expected is None:
                    expected = by_box[tuple(a['box'])], by_box[tuple(b['box'])]
                self.assertEqual((by_box[tuple(a['box'])], by_box[tuple(b['box'])]), expected,
                                 msg=f'{label}, frame {number}')


if __name__ == "__main__":
    unittest.main()
