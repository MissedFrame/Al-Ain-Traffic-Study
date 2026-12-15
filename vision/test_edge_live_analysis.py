"""Deterministic tracking and UVH edge cases. No media, GPU, or host services."""
from datetime import datetime, timedelta, timezone
from itertools import count
from math import inf, nan
from pathlib import Path
import unittest
from unittest.mock import patch

import numpy as np

from compare_live_tracking import _Replay, VEHICLE_LABELS, validate_config
from motion_tracker import MotionTracker
from vision.live_uvh import DelayDetector, EXPIRE_US, LiveUVH, _Frame, _Votes


T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
SID = 'live-test'
BOX = (.1, .2, .3, .4)
SEDAN = ('sedan', .9, BOX)


def detection(label, x=.5, y=.5):
    return dict(label=label, confidence=.9, box=[x-.08, y-.12, x+.08, y])


def sample(us, label='car', *, epoch='first'):
    return _Frame(1, epoch, us + 1, us, 0., {1: (label, BOX)}, b'', 2, 2)


def counting_replay():
    line = validate_config(dict(algorithm='line_crossing_v1', anchor='bottom_center', start=[0, .66],
        end=[1, .66], deadband=.005, stable_observations=2, max_gap_seconds=.5, timezone_name='Asia/Dubai',
        positive_label='To', negative_label='From', eligible_labels=list(VEHICLE_LABELS),
        repeat_policy='every_stable_crossing'))
    return _Replay(line, continuity=True, divider=[.5, .38, .5, 1])


class LiveTrackingEdges(unittest.TestCase):
    def test_closed_divider_boundary_in_both_directions(self):
        for sign in (-1, 1):
            tracker = MotionTracker(live_continuity=True, live_divider=[.5, 0., .5, 1.])
            ids = count(1)
            for n, x in enumerate([.5 - sign*.025]*3 + [.5 + sign*.01, .5 + sign*.010001]):
                row, = tracker.update([detection('car', x)], n, T0 + timedelta(milliseconds=40*n), ids)['objects']
                self.assertEqual(row['track_id'], 1 if n < 4 else 2)

    def test_coincident_motor_births_do_not_double_count(self):
        for label in ('car', 'bus', 'truck', 'motorcycle'):
            for order in (False, True):
                with self.subTest(label=label, reverse=order):
                    replay = counting_replay()
                    for i in range(18):
                        y = .57 + i*.01
                        rows = [detection('truck', .7, y)]
                        if i >= 4:
                            rows.append(detection(label, .7, y))
                        replay.frame(i, T0 + timedelta(milliseconds=40*i), rows[::-1] if order else rows)
                    self.assertEqual(replay.metrics()['confirmed_motor_ids'], 1)
                    self.assertEqual(replay.metrics()['directions'], {'negative_to_positive': 1})

    def test_van_alternating_detector_labels_yields_one_stable_crossing(self):
        for first in ('car', 'bus', 'truck'):
            with self.subTest(first=first):
                labels = [first]*10 + ['bus', 'bus', 'car', 'bus', 'truck', 'car', 'truck', 'bus', 'car']
                replay = counting_replay()
                for n, label in enumerate(labels):
                    replay.frame(n, T0 + timedelta(milliseconds=40*n),
                                 [detection(label, .67, .56 + n*.008)])
                self.assertEqual(replay.metrics()['confirmed_motor_ids'], 1)
                self.assertEqual(replay.metrics()['directions'], {'negative_to_positive': 1})

    def test_van_bridge_keeps_raw_label_and_requires_an_established_recent_unique_match(self):
        for case in ('unique', 'recent_birth', 'stale', 'ambiguous', 'other_side', 'motorcycle', 'disabled'):
            with self.subTest(case=case):
                tracker = MotionTracker(live_continuity=case!='disabled', live_divider=[.5,0.,.5,1.])
                ids = count(1)
                hits = 5 if case=='recent_birth' else 8
                for n in range(hits):
                    rows = [detection('car', .489)]
                    if case=='ambiguous':
                        rows.append(detection('car', .475))
                    tracker.update(rows, n, T0 + timedelta(milliseconds=40*n), ids)
                delay = 140 if case=='stale' else 40
                alternate = detection('motorcycle' if case=='motorcycle' else 'bus',
                                      .511 if case=='other_side' else .489)
                row, = tracker.update([alternate], hits, T0 + timedelta(milliseconds=40*(hits-1)+delay), ids)['objects']
                if case=='unique':
                    self.assertEqual((row['track_id'],row['label'],row['detector_label']), (1,'car','bus'))
                else:
                    self.assertFalse(row['confirmed'])

    def test_two_separate_cars_do_not_merge_on_a_bus_label_change(self):
        replay = counting_replay()
        for n in range(21):
            y = .56 + n*.008
            rows = [detection('bus' if 10 <= n <= 15 else 'car', .64, y), detection('car', .81, y)]
            replay.frame(n, T0 + timedelta(milliseconds=40*n), rows[::(-1 if n%2 else 1)])
        self.assertEqual(replay.metrics()['confirmed_motor_ids'], 2)
        self.assertEqual(replay.metrics()['directions'], {'negative_to_positive': 2})

    def test_motor_birth_priority_and_unchanged_standard_tracker(self):
        rows = [detection('truck'), dict(detection('car'), confidence=.97)]
        for ordered in [rows, rows[::-1]]:
            tracker = MotionTracker(live_continuity=True)
            obj, = tracker.update(ordered, 1, T0, count(1))['objects']
            self.assertEqual((obj['label'], obj['confidence']), ('car', .97))
        standard = MotionTracker()
        self.assertEqual(len(standard.update(rows, 1, T0, count(1))['objects']), 2)
        self.assertNotIn('interruption_recovery', standard.config)
        self.assertEqual(standard.config['duplicate_birth_policy'], 'exact_same_class_box')

    def test_established_overlap_close_neighbours_and_motorcycle_rider_keep_both_ids(self):
        for labels, start in [(('person', 'motorcycle'), .5), (('car', 'truck'), .500001)]:
            tracker = MotionTracker(live_continuity=True)
            ids = count(1)
            for n in range(8):
                rows = [detection(labels[0], .5), detection(labels[1], start if n < 4 else .5)]
                objects = tracker.update(rows, n, T0 + timedelta(milliseconds=n*40), ids)['objects']
                self.assertEqual([obj['track_id'] for obj in objects], [1, 2])

    def test_restarted_vehicle_keeps_new_history_without_reactivating_stale_bus(self):
        tracker = MotionTracker(live_continuity=True)
        ids = count(1)
        for i, (ms, label) in enumerate([(0, 'bus'), (40, 'bus'), (80, 'bus'), (640, 'truck'),
                                         (680, 'truck'), (720, 'bus'), (760, 'truck'), (800, 'bus')]):
            row, = tracker.update([detection(label, .45 if i < 3 else .5)], i,
                                  T0 + timedelta(milliseconds=ms), ids)['objects']
            self.assertEqual(row['track_id'], 1 if i < 3 else 2)
            self.assertEqual(row['first_frame_id'], 0 if i < 3 else 3)
            self.assertEqual(row['detector_label'], label)
            self.assertEqual(row['confirmed'], i == 2 or i >= 5)
        self.assertEqual(tracker.update([], 9, T0 + timedelta(seconds=1.6), ids)['ended_ids'], [1])

    def test_restart_requires_unique_recent_evidence_and_clear_advantage(self):
        for case in ['one_hit', 'two_detections', 'same_prediction', 'older_than_120ms', 'coexisted']:
            with self.subTest(case=case):
                tracker = MotionTracker(live_continuity=True)
                ids = count(1)
                old_x = .50 if case == 'same_prediction' else .45
                for i in range(3):
                    batch = [detection('bus', old_x)]
                    if case == 'coexisted':
                        batch.append(detection('truck', .50))
                    tracker.update(batch, i, T0 + timedelta(milliseconds=i*40), ids)
                for i in range(3, 5 if case != 'one_hit' else 4):
                    tracker.update([detection('truck', .50)], i, T0 + timedelta(milliseconds=520+i*40), ids)
                rows = [detection('bus', .50)]
                if case == 'two_detections':
                    rows.append(detection('truck', .495))
                ms = 810 if case == 'older_than_120ms' else 720
                result = tracker.update(rows, 5, T0 + timedelta(milliseconds=ms), ids)
                self.assertEqual(result['objects'][0]['track_id'], 1)
                if case == 'two_detections':
                    self.assertEqual(len(result['objects']), 2)

    def test_real_measurements_must_bracket_line_within_half_second(self):
        for gap, expected in [(.499999, 1), (.5, 1), (.500001, 0), (.56, 0)]:
            replay = counting_replay()
            for n, seconds in enumerate([0., .04, .08, .08+gap, .12+gap]):
                replay.frame(n, T0 + timedelta(seconds=seconds),
                             [detection('bus', .7, .65 if n < 3 else .67)])
            self.assertEqual(replay.metrics()['crossings'], expected)

    def test_inverted_median_and_deadband_jitter_produce_same_ids(self):
        histories = []
        for divider in ([.5, .1, .5, .9], [.5, .9, .5, .1]):
            tracker = MotionTracker(live_continuity=True, live_divider=divider)
            ids = count(1)
            history = []
            for i, x in enumerate([.48, .48, .48, .499, .5099, .501, .499, .515]):
                row, = tracker.update([detection('truck', x)], i, T0 + timedelta(milliseconds=40*i), ids)['objects']
                history.append(row['track_id'])
            histories.append(history)
        self.assertEqual(histories[0], [1]*7 + [2])
        self.assertEqual(histories[0], histories[1])

    def test_slanted_divider_uses_bottom_center_not_box_center(self):
        for reverse in [False, True]:
            divider = [1., 1., 0., 0.] if reverse else [0., 0., 1., 1.]
            tracker = MotionTracker(live_continuity=True, live_divider=divider)
            ids = count(1)
            for i, y in enumerate([.48, .48, .48, .52]):
                row, = tracker.update([detection('bus', y=y)], i, T0 + timedelta(milliseconds=40*i), ids)['objects']
                self.assertEqual(row['track_id'], 1 if i < 3 else 2)

    def test_tentative_neighbour_vetoes_cross_label_takeover(self):
        tracker = MotionTracker(live_continuity=True)
        ids = count(1)
        for i in range(4):
            rows = [detection('truck')]
            if i == 3:
                rows.append(detection('truck', .53))
            tracker.update(rows, i, T0 + timedelta(milliseconds=40*i), ids)
        row, = tracker.update([detection('bus', .51)], 4, T0 + timedelta(milliseconds=160), ids)['objects']
        self.assertNotIn(row['track_id'], [1, 2])
        self.assertFalse(row['confirmed'])

    def test_temporarily_occluded_confirmed_id_never_outputs_predicted_box(self):
        tracker = MotionTracker(live_continuity=True)
        ids = count(1)
        for i in range(3):
            tracker.update([detection('truck')], i, T0 + timedelta(milliseconds=40*i), ids)
        for i, ms in enumerate([120, 280, 600], 3):
            self.assertEqual(tracker.update([], i, T0 + timedelta(milliseconds=ms), ids)['objects'], [])
        row, = tracker.update([detection('truck')], 6, T0 + timedelta(seconds=1), ids)['objects']
        self.assertEqual((row['track_id'], row['track_hits']), (1, 4))
        result = tracker.update([detection('truck')], 7, T0 + timedelta(seconds=2.500001), ids)
        self.assertEqual(result['ended_ids'], [1])
        self.assertEqual(result['objects'][0]['track_id'], 2)

    def test_invalid_detection_does_not_partially_advance_frame(self):
        tracker = MotionTracker(live_continuity=True)
        ids = count(1)
        first = [detection('bus')]
        tracker.update(first, 1, T0, ids)
        for bad in [dict(detection('car'), confidence=nan), dict(detection('truck'), box=[0, 0, inf, 1])]:
            with self.assertRaises(ValueError):
                tracker.update(first + [bad], 2, T0 + timedelta(seconds=10), ids)
        row, = tracker.update(first, 2, T0 + timedelta(milliseconds=40), ids)['objects']
        self.assertEqual((row['track_id'], row['track_hits']), (1, 2))

    def test_duplicates_same_label_never_create_two_births(self):
        tracker = MotionTracker(live_continuity=True)
        ids = count(1)
        for i in range(10):
            rows = tracker.update([detection('bus')]*2, i, T0 + timedelta(milliseconds=40*i), ids)['objects']
            self.assertEqual([o['track_id'] for o in rows], [1])


class LiveVoteEdges(unittest.TestCase):
    def test_microsecond_evidence_boundaries(self):
        for middle, last, expected in [
                (199_999, 500_000, 'UNKNOWN'), (200_000, 499_999, 'PENDING'),
                (200_000, 500_000, 'LV'), (300_001, 500_000, 'UNKNOWN')]:
            with self.subTest(middle=middle, last=last):
                voter = _Votes(SID)
                for us in [0, middle, last]:
                    voter.score(sample(us), [SEDAN])
                self.assertEqual(voter.tracks[1].decision[0], expected)

    def test_ambiguous_person_or_unmapped_detection_blocks_identity_transfer(self):
        for competitor in ['person', 'detection']:
            voter = _Votes(SID)
            for us in [0, 200_000, 500_000]:
                frame = sample(us)
                rows = [SEDAN]
                if competitor == 'person':
                    frame.objects[2] = ('person', BOX)
                else:
                    rows.append(('unmapped', .99, BOX))
                voter.score(frame, rows)
            self.assertEqual(voter.tracks[1].decision, ('UNKNOWN', 'no_matched_views'))
            self.assertFalse(voter.tracks[1].views)

    def test_same_class_endpoint_cannot_replace_conflicting_independent_view(self):
        voter = _Votes(SID)
        for us, label in [(0, 'sedan'), (200_000, 'truck'), (400_000, 'sedan'), (520_000, 'suv')]:
            voter.score(sample(us), [(label, .94, BOX)])
        self.assertEqual(voter.tracks[1].support, 2)
        self.assertEqual(voter.tracks[1].decision, ('UNKNOWN', 'insufficient_agreeing_views'))

    def test_motorcycle_recovery_is_limited_to_detector_family(self):
        for raw, expected in [('motorcycle', 'MC'), ('car', 'UNKNOWN'), ('bus', 'UNKNOWN')]:
            voter = _Votes(SID)
            for us in [0, 200_000, 500_000]:
                voter.score(sample(us, raw), [('two wheeler', .95, BOX)])
            self.assertEqual(voter.tracks[1].decision[0], expected)

    def test_expiry_and_timestamp_reset_never_reuse_an_old_vote(self):
        voter = _Votes(SID)
        first, = voter.score(sample(0), [SEDAN])
        self.assertEqual(voter.expire(EXPIRE_US), [])
        expired, = voter.expire(EXPIRE_US+1)
        self.assertEqual(expired['study_class'], 'UNKNOWN')
        resumed, = voter.score(sample(EXPIRE_US+2), [SEDAN])
        reset, = voter.score(sample(0, epoch='new'), [SEDAN])
        for row in [resumed, reset]:
            self.assertEqual((row['supporting_views'], row['study_class']), (1, 'PENDING'))
        self.assertEqual([r['revision'] for r in [first, expired, resumed, reset]], [1, 2, 3, 4])

    def test_invalid_sample_clocks_invalidate_queued_frame(self):
        bgr = np.zeros((2, 2, 3), np.uint8)
        for relative in [nan, inf, -1., None, True, .2, .199999]:
            with self.subTest(relative=relative):
                client = LiveUVH(Path('.'), SID, lambda _: None, detector=DelayDetector(0))
                client.ready.set()  # Test queue admission synchronously with no worker.
                meta = dict(session_id=SID, frame_id=1, width=2, height=2,
                            source_time=dict(epoch='e', relative_seconds=.2),
                            objects=[dict(label='car', track_id=SID+':1', observed=True,
                                          confirmed=True, box=BOX)])
                client.submit_frame(bgr, meta)
                self.assertIsNotNone(client._pending)
                meta['source_time']['relative_seconds'] = relative
                client.submit_frame(bgr, meta)
                self.assertIsNone(client._pending)
                self.assertEqual((client.metrics['untimed'], client.metrics['dropped']), (1, 1))
                client.close()

    def test_unavailable_capacity_never_relabels_an_existing_track(self):
        voter = _Votes(SID)
        with patch('vision.live_uvh.MAX_TRACKS', 1):
            voter.score(sample(0), [SEDAN])
            frame = sample(200_000)
            frame.objects = {2: ('bus', BOX)}
            with self.assertRaises(OverflowError):
                voter.score(frame, [('truck', .99, BOX)])
        self.assertEqual(set(voter.tracks), {1})
        self.assertEqual(voter.tracks[1].views[0][1].study_class, 'LV')
