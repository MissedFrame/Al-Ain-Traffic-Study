"""Opt-in HSR prioritisation with real field scheduling and synthetic evidence."""

from datetime import timedelta
import unittest

import numpy as np

import test_field_dense as fixture
from test_field_coverage import sample
from vision import field_dense as dense
from vision.field_coverage import CoverageVotes
from vision.field_state import CameraState, ORIGIN, counting_line


SCENE = "hsr_precision"


def camera(line=(0, 0.5, 1, 0.5)):
    return CameraState("test", "e", counting_line(list(line)), {"scene_profile": SCENE})


class PriorityTests(unittest.TestCase):
    def test_gate_priority_excludes_known_and_vetoed_neighbours(self):
        state = camera()
        image = np.zeros((719, 1279, 3), np.uint8)
        boxes = {1: ("car", (0.82, 0.4, 0.92, 0.5)),
                 2: ("car", (0.82, 0.52, 0.92, 0.57)),
                 3: ("car", (0.72, 0.41, 0.8, 0.5))}
        for i in range(4, 10):
            boxes[i] = ("car", (0.05, i / 30 - 0.02, 0.12, i / 30))
        state.active[2] = {"study_class": "LV"}
        state.votes.support[3] = None
        _, crop = dense.select(image, boxes, state)
        self.assertEqual(crop.targets, {1})
        self.assertEqual((crop.gate_targets, crop.priority_targets), (1, 1))
        other = CameraState("test", "e", state.line, {"scene_profile": "dense_recovery"})
        self.assertNotEqual(other.policy, state.policy)
        self.assertFalse(state.tracker.dense_traffic)

    def test_prior_crossing_and_finite_gate_geometry(self):
        state = camera((0, 0.5, 0.25, 0.5))
        boxes = {1: ("car", (0.12, 0.1, 0.20, 0.18)),
                 2: ("car", (0.82, 0.4, 0.92, 0.5)),
                 3: ("car", (0.72, 0.45, 0.80, 0.5))}
        for passed in ("crossings", "gate_events"):
            state.active[1] = {passed: 1}
            _, crop = dense.select(np.zeros((720, 1280, 3), np.uint8), boxes, state)
            self.assertEqual((crop.gate_targets, crop.priority_targets), (0, 1))
            self.assertEqual(crop.targets, {1})

    def test_reserves_third_view_for_full_frame_and_still_vetoes_conflicts(self):
        for match in ("sedan", "van"):
            votes = CoverageVotes("episode", reserve_primary=True)
            for stamp in (0, 250_000, 500_000):
                self.assertIsNone(sample(votes, stamp, extra=True))
            self.assertEqual(len(votes.support[1]), 2)
            result = sample(votes, 750_000, match=match)
            if match == "sedan":
                self.assertEqual(result, ("LV", "corroborated_field_views", 3))
                self.assertIsNone(sample(votes, 850_000, match="van"))
            else:
                self.assertIsNone(result)
            self.assertIsNone(votes.support[1])

    def test_repeat_is_flagged_across_segments_without_suppressing_return_trip(self):
        state = camera()
        for segment in range(2):
            result = state.segment()
            for bottom in ([0.45] * 4 + [0.55] * 4 if segment == 0 else [0.45] * 4):
                fid = state.frame_id + 1
                obj = dict(track_id=f"{state.session}:1", label="car", observed=True, confirmed=True,
                           box=[0.43, bottom - 0.10, 0.53, bottom])
                metadata = dict(frame_id=fid, session_id=state.session, objects=[obj], tracking=dict(ended_ids=[]))
                result.observe(metadata, ORIGIN + timedelta(milliseconds=fid * 40), fid * 40_000)
            out = result.result()
            self.assertEqual(out["crossings"], segment + 1)
            self.assertEqual(len(out["events"]), 1)
            self.assertEqual(out["crossing_review_flags"], [] if not segment else
                             [dict(track_id=1, crossing_index=2, elapsed_us=out["events"][0]["elapsed_us"])])


class PrecisionWorkerTests(unittest.TestCase):
    def make_engine(self, **options):
        maker = fixture.DenseWorkerTests()
        self.addCleanup(maker.doCleanups)
        return maker.make_engine(**options)

    def process(self, engine, scene=SCENE, **options):
        return fixture.DenseWorkerTests.process(engine, scene=scene, **options)

    def test_production_geometry_and_known_labels_unchanged_and_crop_budget_bounded(self):
        for primary in ((80_000, 600_000), (80_000, 320_000, 600_000), ()):
            prod, dense_engine, trial = [self.make_engine(primary=primary) for _ in range(3)]
            a = self.process(prod, scene=None, length=24)
            b = self.process(dense_engine, scene="dense_recovery", length=24)
            c = self.process(trial, length=24)
            self.assertEqual(c["policy_id"], dense.PRECISION_POLICY)
            self.assertEqual(a["checkpoint"]["motion"], c["checkpoint"]["motion"])
            for name in ("events", "movements", "gate_events"):
                self.assertEqual(a[name], [dict(row, study_class=a["tracks_detail"][0]["study_class"])
                                           for row in c[name]])
            self.assertLessEqual(c["uvh_samples"], b["uvh_samples"])
            self.assertEqual(c["uvh_samples"] - c["telemetry"]["coverage_samples"], a["uvh_samples"])
            self.assertGreater(c["telemetry"]["precision_gate_targets"], 0)
            self.assertEqual(c["telemetry"]["precision_repeats"], 0)
            self.assertEqual(c["counts"]["UNKNOWN"], int(not primary))
            if len(primary) == 3:
                self.assertEqual(a["tracks_detail"], c["tracks_detail"])
                self.assertLess(c["uvh_samples"], b["uvh_samples"])

    def test_sticky_veto_and_checkpoint_replay(self):
        original, restored = [self.make_engine(crop_class="van") for _ in range(2)]
        saved = self.process(original, length=8)["checkpoint"]
        continued = self.process(original, length=12, seq=1)
        replay = self.process(restored, length=12, seq=1, restore_checkpoint=saved)
        for result in (continued, replay):
            self.assertEqual(result["crossing_counts"]["UNKNOWN"], 1)
            self.assertEqual(result.pop("telemetry")["coverage_samples"], 0)
        self.assertEqual(continued, replay)
        with self.assertRaisesRegex(ValueError, "Checkpoint"):
            self.process(restored, length=12, seq=1, scene="dense_recovery", restore_checkpoint=saved)


if __name__ == "__main__":
    unittest.main()
