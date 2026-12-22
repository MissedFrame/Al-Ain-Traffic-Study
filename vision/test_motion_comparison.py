"""Synthetic tests for the simulated-camera motion and motorcycle candidate."""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from fractions import Fraction
import hashlib
from itertools import count
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
from OTVision.domain.detection import Detection

from detection_refinement import ReplayMotorcycleROI
from motion_tracker import MotionTracker
from test_worker import FakeDetector
from worker import WorkerError, run_worker


class HeavyComparisonTests(unittest.TestCase):
    def replay(self, *, original='truck', primary_hits=20, alternate_hits=2,
               step=.04, gap=.16, miss=False, competitor=False, offset=0.,
               alternate=None, enabled=True, divider=False):
        tracker = MotionTracker()
        tracker.configure_live(True, [.5, 0, .5, 1] if divider else None,
                               experimental_heavy=enabled)
        raw = 'bus' if original == 'truck' else 'truck'
        ids, frames = count(1), count(1)
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)

        def point(label, shift=0.):
            return dict(label=label, box=[.38+shift, .4, .58+shift, .6], confidence=.8)

        def update(at, items):
            return tracker.update(items, next(frames), start + timedelta(seconds=at), ids)['objects']

        seq = [original]*primary_hits + (alternate or [raw]*alternate_hits)
        for n, label in enumerate(seq):
            row, = update(n*step, [point(label)])
            self.assertEqual(row['track_id'], 1)
        last = (len(seq)-1)*step
        if miss:
            self.assertFalse(update(last+.04, []))
        boxes = [point(raw, offset)]
        if competitor:
            boxes.append(point(raw, .01))
        return update(last+gap, boxes)

    def test_established_unique_bus_or_truck_may_keep_two_strong_alternates(self):
        for original in ('bus', 'truck'):
            for miss in (True, False):
                row, = self.replay(original=original, miss=miss, gap=.2)
                self.assertEqual((row['track_id'], row['label'], row['confirmed']), (1, original, True))
                self.assertNotEqual(row['detector_label'], original)
                baseline, = self.replay(original=original, miss=miss, gap=.2, enabled=False)
                self.assertNotEqual(baseline['track_id'], 1)

    def test_missing_ambiguous_or_inconsistent_evidence_stays_separate(self):
        for options in [dict(gap=.200001), dict(alternate_hits=1),
                        dict(primary_hits=9, step=.08), dict(primary_hits=14),
                        dict(offset=.03), dict(competitor=True), dict(miss=True, alternate_hits=3, offset=.03),
                        dict(offset=.04, divider=True, gap=.08), dict(alternate=['car']*3),
                        dict(alternate=['bus','car','bus'])]:
            with self.subTest(options=options):
                self.assertTrue(all(r['track_id'] != 1 for r in self.replay(**options)))
        row, = self.replay(alternate=['car']*3, enabled=False)
        self.assertEqual(row['track_id'], 1)

    def test_policy_is_locked_and_not_enabled_by_default(self):
        tracker = MotionTracker(live_continuity=True)
        self.assertEqual(tracker.config['bus_truck_continuity']['policy_id'], 'bus_truck_v2')
        with self.assertRaises(ValueError):
            tracker.configure_live(False, None, experimental_heavy=True)
        tracker.configure_live(True, None, experimental_heavy=True)
        tracker.update([], 1, datetime.now(timezone.utc), count(1))
        with self.assertRaises(ValueError):
            tracker.configure_live(True, None)


class MotorcycleCropTests(unittest.TestCase):
    def setUp(self):
        self.roi = ReplayMotorcycleROI()
        self.image = np.zeros((360, 640, 3), dtype=np.uint8)
        self.image[158:318, :200] = 33
        self.image[158:318, 440:] = 66
        self.frame = dict(data=self.image, source='test', output='', occurrence=None, frame=1)
        self.base = FakeDetector([])._predict(self.frame)

    def apply(self, detections, seconds=0.):
        return self.roi.apply(FakeDetector(detections), self.frame, self.base,
                              dict(relative_seconds=seconds))

    def test_budget_preserves_primary_frames_and_recovers(self):
        def probe(second, elapsed):
            _, stats = self.roi.apply(FakeDetector([]), self.frame, self.base,
                                      dict(relative_seconds=second), primary_ms=elapsed)
            return stats['passes'], stats['deferred']
        self.assertEqual([probe(i, 550) for i in range(10)], [(0,1)]*9 + [(1,0)])
        self.assertEqual(probe(10, 500), (0,1))
        self.assertEqual(probe(11, 15), (1,0))
        self.assertEqual(probe(11.04, 15), (0,0))

    def test_map_both_strips_and_reject_seam_clips_low_scores_and_other_classes(self):
        boxes = [Detection('motorcycle', .7, 10, 30, 15, 12),
                 Detection('motorcycle', .9, 320, 230, 14, 19),
                 Detection('motorcycle', .9, 320, 155, 14, 19),
                 Detection('motorcycle', .9, 320, 178, 14, 19),
                 Detection('motorcycle', .9, 320, 192, 14, 19),
                 Detection('motorcycle', .9, 0, 30, 15, 12),
                 Detection('motorcycle', .9, 10, 30, -1, 12),
                 Detection('motorcycle', .9, float('nan'), 30, 15, 12),
                 Detection('motorcycle', .26, 210, 30, 15, 12),
                 Detection('car', .99, 210, 30, 15, 12)]
        output, stats = self.apply(boxes)
        self.assertEqual([(d.x, d.y) for d in output.detections], [(608,196), (10,188)])
        self.assertEqual((stats['passes'], stats['accepted'], stats['candidates']), (1,2,9))
        self.assertFalse(self.base.detections)

    def test_mosaic_preserves_original_pixels_and_is_rate_limited_by_source_clock(self):
        seen = []
        detector = FakeDetector([])
        predict = detector._predict
        detector._predict = lambda f: seen.append(f['data']) or predict(f)
        for seconds, expected in [(0.,1), (.04,0), (.199999,0), (.2,1), (.2,0), (2.,1)]:
            result, stats = self.roi.apply(detector, self.frame, self.base, dict(relative_seconds=seconds))
            self.assertIs(result, self.base)
            self.assertEqual(stats['passes'], expected)
        self.assertEqual(len(seen), 3)
        self.assertEqual(seen[0].shape, (352,352,3))
        np.testing.assert_array_equal(seen[0][:160], self.image[158:318,:352])
        np.testing.assert_array_equal(seen[0][192:], self.image[158:318,-352:])
        self.assertTrue(np.all(seen[0][160:192] == 114))
        self.assertFalse(np.shares_memory(seen[0], self.image))

    def test_no_double_birth_from_overlap_and_no_changes_to_primary_boxes(self):
        saved = [Detection('motorcycle', .32, 20, 208, 10, 20),
                 Detection('car', .4, 50, 208, 12, 20), Detection('person', .4, 100, 208, 12, 20)]
        self.base = FakeDetector(saved)._predict(self.frame)
        result, stats = self.apply([Detection('motorcycle', .9, x, y, w, 20)
            for x,y,w in [(21,50,10), (50,50,12), (100,50,12), (310,50,10), (22,242,10)]])
        self.assertEqual(result.detections[:3], saved)
        self.assertEqual([d.x for d in result.detections[3:]], [100,310])
        self.assertEqual((stats['accepted'], stats['duplicates']), (2,3))

    def test_cap_and_dimensions(self):
        boxes = [Detection('motorcycle', .9, 3+i*10, 20, 9, 10) for i in range(30)]
        self.assertEqual(self.apply(boxes)[1]['accepted'], 16)
        self.base = FakeDetector([Detection('car', .7, 40, 15, 5, 5)]*299)._predict(self.frame)
        self.assertEqual(self.apply(boxes, .2)[1]['accepted'], 1)
        with self.assertRaisesRegex(ValueError, 'timestamp'):
            self.apply([], float('nan'))
        self.frame['data'] = np.zeros((16,32,3), np.uint8)
        self.assertEqual(self.apply([], .4)[1]['passes'], 0)

    def test_normalized_crops_for_hd_and_portrait_map_to_the_original_pixels(self):
        self.frame['data'] = np.zeros((720,1280,3), np.uint8)
        # Native 704x320 tiles downsampled into 640x291 strips. The second
        # starts at (576, 315) in the original and (0, 349) in the mosaic.
        result, stats = self.apply([Detection('motorcycle', .8, 100, 449, 10, 12)])
        self.assertEqual(stats['accepted'], 1)
        box, = result.detections
        np.testing.assert_allclose((box.x, box.y, box.w, box.h),
                                   (686, 315+100*320/291, 11, 12*320/291))
        self.frame['data'] = np.zeros((720,360,3), np.uint8)
        result, stats = self.apply([Detection('motorcycle', .8, 42, 35, 10, 10)], .2)
        self.assertEqual(stats['accepted'], 1)
        self.assertEqual(result.detections[0].y, round(.66*720)-10)

    def test_worker_emits_hash_bound_profile_and_separate_counters_only_in_comparison(self):
        def capture(marker):
            source = SimpleNamespace(pts=0, time_base=Fraction(1,25), to_ndarray=lambda **kw:self.image)
            container = SimpleNamespace(streams=SimpleNamespace(video=[SimpleNamespace()]),
                                        decode=lambda _: [source])
            av = SimpleNamespace(open=lambda *a, **kw:nullcontext(container))
            rows = []
            with patch.dict('os.environ', TRAFFIC_COMPARE_MOTION=marker):
                run_worker(__file__, weights=Path('unused'), session_id='test', max_fps=30,
                           offline=False, max_frames=1, simulate_live=True, engine='openvino',
                           live_continuity=True, live_divider=[.5,.38,.5,1.], av_module=av,
                           detector=FakeDetector([]), trackers=MotionTracker(), emit=rows.append)
            return rows[0]['live_tracking_profile'], next(x for x in rows if x['type']=='frame')
        profile, frame = capture('1')
        digest = profile.pop('policy_sha256')
        self.assertEqual(digest, hashlib.sha256(json.dumps(profile, sort_keys=True,
                                                          separators=(',', ':')).encode()).hexdigest())
        self.assertEqual(profile['tracker']['bus_truck_continuity']['policy_id'], 'experimental_heavy_v3')
        self.assertEqual(profile['tracker']['motorcycle_roi'], self.roi.config)
        self.assertEqual(frame['motorcycle_roi']['passes'], 1)
        self.assertNotIn('motorcycle_roi', frame['stages_ms'])
        baseline, frame = capture('0')
        self.assertEqual(baseline['tracker']['bus_truck_continuity']['policy_id'], 'bus_truck_v2')
        self.assertNotIn('motorcycle_roi', baseline['tracker'])
        self.assertNotIn('motorcycle_roi', frame)

    def test_comparison_rejects_incompatible_simulated_settings_before_loading_detector(self):
        with patch.dict('os.environ', TRAFFIC_COMPARE_MOTION='1'):
            for opts in [dict(live_continuity=False), dict(input_height=384, live_continuity=True)]:
                with self.assertRaisesRegex(WorkerError, 'Motion comparison'):
                    run_worker(__file__, weights=Path('unused'), session_id='test', max_fps=30,
                               offline=False, max_frames=1, simulate_live=True, engine='openvino', **opts)
