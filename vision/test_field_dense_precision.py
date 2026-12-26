"""CPU-only scheduling, proof and checkpoint checks for the dense comparison."""
import unittest

import numpy as np

import test_field_dense as fixture
import test_field_worker as worker_fixture
from test_field_coverage import sample
from vision import field_dense as dense
from vision.field_coverage import CoverageVotes
from vision.field_state import CameraState, counting_line


SCENE = "dense_precision"


def camera(scene=SCENE):
    return CameraState("cam", "epoch", counting_line([0.25, 0.5, 0.75, 0.5]), {"scene_profile": scene})


class DensePrecisionTests(unittest.TestCase):
    def test_profile_isolation(self):
        trial = camera()
        self.assertEqual(trial.policy_id, dense.DENSE_PRECISION_POLICY)
        self.assertTrue(trial.precision and trial.dense_precision)
        self.assertFalse(trial.tracker.dense_traffic)
        self.assertTrue(trial.tracker.protect_recent)
        self.assertEqual(trial.tracker.recovery_min_confidence, .25)
        self.assertFalse(camera("standard").tracker.protect_recent)
        self.assertNotIn("protect_recent", camera("hsr_precision").tracker.config)
        self.assertIn("protect_recent", trial.tracker.config)
        self.assertNotEqual(trial.policy, camera("hsr_precision").policy)
        for scene, other in (("parallel_precision", "standard"), ("overhead_precision", "overhead")):
            a, b = camera(scene), camera(other)
            self.assertEqual((a.policy_id, a.policy, a.coverage), (b.policy_id, b.policy, b.coverage))
            self.assertFalse(a.precision)
        self.assertFalse(camera("parallel_precision").coverage)

    def test_only_finite_gate_slots_and_available_support(self):
        state = camera()
        boxes = {1: ("car", (0.4, 0.4, 0.5, 0.5)), 2: ("car", (0.8, 0.4, 0.9, 0.5)),
                 3: ("car", (0.35, 0.1, 0.45, 0.2))}
        def eligible(t):
            return dense.precision_candidates(boxes, state, elapsed_us=t)
        self.assertEqual(eligible(0), {1})
        self.assertEqual(dense.precision_candidates(boxes, camera("hsr_precision")), {1, 2, 3})
        sample(state.votes, 0)
        self.assertFalse(eligible(199_999))
        self.assertEqual(eligible(200_000), {1})
        sample(state.votes, 200_000, extra=True)
        self.assertFalse(eligible(499_999))
        self.assertEqual(eligible(500_000), {1})
        sample(state.votes, 500_000, extra=True)
        self.assertFalse(eligible(900_000))

    def test_half_size_odd_crop_prefers_primary_and_keeps_competing_neighbours(self):
        state = camera()
        state.line = counting_line([0.05, 0.5, 0.95, 0.5])
        boxes = {1: ("car", (0.09, 0.4, 0.18, 0.5)),
                 2: ("car", (0.82, 0.4, 0.9, 0.5)), 3: ("car", (0.72, 0.4, 0.8, 0.5))}
        sample(state.votes, 0)
        image = np.zeros((719, 1279, 3), np.uint8)
        pixels, crop = dense.select(image, boxes, state)
        self.assertTrue(np.shares_memory(pixels, image))
        self.assertEqual(pixels.shape, (360, 640, 3))
        self.assertEqual(crop.targets, {1})
        box = boxes[1][1]
        detections = [("sedan", .95, fixture.relative(box, crop.bounds))]
        self.assertAlmostEqual(crop.matches({1: box}, detections)[1].overlap, 1)
        self.assertFalse(crop.matches({1: box, 4: box}, detections))

    def test_strong_primary_can_replace_but_never_double_count_second_crop(self):
        for enabled in (False, True):
            votes = CoverageVotes("episode", reserve_primary=True, dense_precision=enabled)
            for stamp in (0, 250_000):
                self.assertIsNone(sample(votes, stamp, extra=True))
            self.assertFalse(votes.can_supplement(1, 750_000))
            self.assertIsNone(sample(votes, 320_000))
            self.assertEqual(len(votes.support[1]), 2)
            self.assertIsNone(sample(votes, 500_000, extra=True))
            verdict = sample(votes, 520_000, extra=True)
            if enabled:
                self.assertEqual(verdict, ("LV", "corroborated_field_views", 3))
                self.assertEqual([(t, extra) for t, _, extra in votes.support[1]],
                                 [(0, True), (320_000, False), (520_000, True)])
            else:
                self.assertIsNone(verdict)
        for change in (dict(score=0.599), dict(match="van"), dict(neighbour=True), dict(match=None)):
            votes = CoverageVotes("episode", dense_precision=True)
            sample(votes, 0, extra=True)
            sample(votes, 250_000, extra=True)
            self.assertIsNone(sample(votes, 320_000, **change))
            self.assertIsNone(sample(votes, 600_000, extra=True))


class DensePrecisionWorkerTests(unittest.TestCase):
    def engine(self, primary=(80_000, 600_000)):
        example = worker_fixture.FieldWorkerTests()
        example.setUp()
        self.addCleanup(example.doCleanups)
        self.addCleanup(example.tearDown)
        example.engine.analyze = fixture.analyze
        predict = example.gpu.predict
        def sparse(frame):
            detections = predict(frame)
            if frame.width == 32:
                return detections if frame.elapsed_us in primary else []
            self.assertEqual((frame.width, frame.height), (16, 12))
            bounds = (0.25, 0.25, 0.75, 0.75)
            return [(label, confidence, fixture.relative(box, bounds)) for label, confidence, box in detections]
        example.gpu.predict = sparse
        return example

    def process(self, engine, scene=SCENE, **changes):
        return fixture.DenseWorkerTests.process(engine, scene=scene, **changes)

    def test_preserves_motion_known_classes_and_primary_cadence(self):
        for primary in ((80_000, 600_000), (80_000, 320_000, 600_000), ()):
            prod, trial = [self.engine(primary) for _ in range(2)]
            a, b = self.process(prod, scene=None, length=21), self.process(trial, length=21)
            self.assertEqual(a["checkpoint"]["motion"], b["checkpoint"]["motion"])
            self.assertEqual(a["uvh_samples"], b["uvh_samples"] - b["telemetry"]["coverage_samples"])
            self.assertLessEqual(b["telemetry"]["coverage_samples"], 2)
            self.assertEqual(b["crossing_counts"]["UNKNOWN"], int(not primary))
            if len(primary) == 3:
                self.assertEqual(a["tracks_detail"], b["tracks_detail"])

    def test_empty_crop_attempt_does_not_consume_a_later_independent_view_in_the_same_slot(self):
        # The first two observations are 80 and 280 ms. At 560 ms the overall
        # span is still too short. At 640 ms, the same 250 ms slot can close it.
        engine = self.engine(primary=(80_000,))
        head = self.process(engine, length=15)
        self.assertEqual(head["counts"]["UNKNOWN"], 1)
        self.assertEqual(head["telemetry"]["coverage_samples"], 1)
        resumed = self.engine(primary=(80_000,))
        tail = self.process(resumed, length=4, seq=1, restore_checkpoint=head["checkpoint"])
        self.assertEqual(tail["telemetry"]["coverage_samples"], 1)
        self.assertEqual(tail["counts"]["LV"], 1)
        self.assertEqual(tail["crossing_counts"]["LV"], 1)
        support = tail["checkpoint"]["coverage_support"][0][1]
        self.assertEqual([(ts, extra) for ts, _, extra in support],
                         [(80_000, False), (280_000, True), (640_000, True)])

    def test_restores_active_evidence_and_sampling_intervals(self):
        original, restored = self.engine(), self.engine()
        saved = self.process(original, length=8)["checkpoint"]
        continued = self.process(original, length=8, seq=1)
        replay = self.process(restored, length=8, seq=1, restore_checkpoint=saved)
        for result in (continued, replay):
            result.pop("telemetry")
        self.assertEqual(continued, replay)
        self.assertEqual(replay["crossing_counts"]["LV"], 1)
        with self.assertRaisesRegex(ValueError, "Checkpoint"):
            self.process(restored, length=8, seq=1, scene="hsr_precision", restore_checkpoint=saved)


if __name__ == "__main__":
    unittest.main()
