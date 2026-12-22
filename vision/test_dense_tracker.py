"""Dense traffic association comparisons with deterministic 25 FPS traces."""

from datetime import datetime, timedelta, timezone
from itertools import count
import unittest

from vision.motion_tracker import MotionTracker


def box(x, confidence=.91, label="motorcycle"):
    return dict(label=label, confidence=confidence, box=[x-.015, .46, x+.015, .54])


class DenseTrackerTests(unittest.TestCase):
    def play(self, trace, dense=True, **options):
        tracker = MotionTracker(live_continuity=True, dense_traffic=dense, **options)
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        ids = count(1)
        return [tracker.update(dets, fid, start + timedelta(seconds=fid/25), ids)["objects"]
                for fid, dets in trace]

    def test_default_policy_is_unchanged_and_opt_in_is_explicit(self):
        standard = MotionTracker(live_continuity=True)
        self.assertNotIn("dense_traffic", standard.config)
        self.assertNotIn("confirmed_recovery", standard.config)
        with self.assertRaises(ValueError):
            MotionTracker(dense_traffic=1)
        config = MotionTracker(live_continuity=True, dense_traffic=True).config
        self.assertEqual(config["dense_traffic"]["policy_id"], "recent_motor_association_v1")
        self.assertEqual(config["min_hits"], 3)
        self.assertEqual(config["min_confidence"], .27)
        self.assertEqual(config["confirmed_recovery"]["min_confidence"], .25)

    def test_small_adjacent_entrant_cannot_inherit_the_last_riders_id(self):
        trace = [(i, [box(.5)]) for i in range(3)] + [(3, [box(.534)])]
        self.assertEqual(self.play(trace, dense=False)[-1][0]["track_id"], 1)
        entrant, = self.play(trace)[-1]
        self.assertEqual(entrant["track_id"], 2)
        self.assertFalse(entrant["confirmed"])

    def test_short_occlusion_prefers_recent_id_over_stale_neighbour(self):
        trace = [(i, [box(.5), box(.516)]) for i in (1, 2, 3)]
        trace += [(6, [box(.516)]), (10, [box(.516)]), (11, [box(.507)])]
        self.assertEqual(self.play(trace, dense=False)[-1][0]["track_id"], 1)
        self.assertEqual(self.play(trace)[-1][0]["track_id"], 2)

    def test_distant_third_hit_does_not_confirm_a_tentative_vehicle(self):
        trace = [(1, [box(.5)]), (2, [box(.5)]), (8, [box(.5)])]
        self.assertTrue(self.play(trace, dense=False)[-1][0]["confirmed"])
        self.assertFalse(self.play(trace)[-1][0]["confirmed"])
        # Confirmed, stationary vehicles can still survive a 240 ms occlusion.
        confirmed = [(0, [box(.5)])] + trace
        self.assertEqual(self.play(confirmed)[-1][0]["track_id"], 1)

    def test_weak_recovery_never_births_confirms_or_reanchors(self):
        trace = [(0, [box(.5, .26)]), (1, [box(.5)]), (2, [box(.5)])]
        trace += [(3, [box(.5, .26)]), (4, [box(.5)])]
        trace += [(i, [box(.5, .26)]) for i in range(5, 9)]
        rows = self.play(trace)
        self.assertFalse(rows[0])
        self.assertFalse(rows[3])
        self.assertTrue(rows[4][0]["confirmed"])
        for i in (5, 6, 7):
            self.assertEqual(rows[i][0]["track_id"], 1)
            self.assertEqual(rows[i][0]["confidence"], .26)
        self.assertFalse(rows[8])

    def test_ambiguous_weak_match_and_overlapping_primary_birth_are_vetoed(self):
        trace = [(i, [box(.5), box(.506)]) for i in range(3)]
        self.assertFalse(self.play(trace + [(3, [box(.503, .26)])])[-1])
        primary = box(.503, label="truck")
        rows = self.play(trace + [(3, [box(.5, .26), primary])])[-1]
        self.assertEqual([r["label"] for r in rows], ["truck"])
        self.assertFalse(rows[0]["confirmed"])

    def test_nonmotor_detections_keep_original_behavior(self):
        trace = [(i, [box(.5, label="person")]) for i in range(3)]
        trace += [(3, [box(.5, .26, "person")]), (4, [box(.534, label="person")])]
        self.assertEqual(self.play(trace), self.play(trace, dense=False))

    def test_motion_predictions_do_not_create_observations(self):
        trace = [(i, [box(.31+i*.008)]) for i in range(8)]
        trace += [(8, []), (9, []), (10, [box(.39)])]
        rows = self.play(trace)
        self.assertFalse(rows[8] or rows[9])
        self.assertEqual(rows[-1][0]["track_id"], 1)
        self.assertEqual(rows[-1][0]["box"], box(.39)["box"])


if __name__ == "__main__":
    unittest.main()
