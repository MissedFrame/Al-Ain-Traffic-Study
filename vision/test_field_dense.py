"""Field-worker tests with real tracking, competition, checkpoints and synthetic UVH evidence."""

import json
from types import SimpleNamespace
import unittest

import numpy as np

import test_field_worker as fixture
from test_field_movement_worker import profile as movement
from vision import field_dense as dense
from vision.field_state import CameraState, counting_line


SCENE = "dense_recovery"
BOX = (0.4, 0.4, 0.5, 0.5)


def relative(box, bounds):
    x, y, right, bottom = bounds
    l, t, r, b = box
    return ((l - x) / (right - x), (t - y) / (bottom - y),
            (r - x) / (right - x), (b - y) / (bottom - y))


class DenseSelectionTests(unittest.TestCase):
    def test_one_slot_per_quarter_second_only_for_observed_small_motorists(self):
        obj = dict(confirmed=True, observed=True, label="car", box=BOX, track_hits=42)
        self.assertTrue(dense.extra_due(dict(objects=[obj]), 250_000, 0))
        self.assertFalse(dense.extra_due(dict(objects=[obj]), 249_999, 0))
        for change in (dict(confirmed=False), dict(observed=False), dict(label="bicycle"),
                       dict(box=(0, 0.1, 0.1, 0.3)), dict(box=(0.1, 0.1, 0.6, 0.5))):
            self.assertFalse(dense.extra_due(dict(objects=[obj | change]), 250_000, 0))

    def test_odd_resolution_native_crop_prioritizes_line_and_retains_competition(self):
        line = counting_line([0, 0.5, 1, 0.5])
        state = CameraState("test", "e", line, {"scene_profile": SCENE})
        self.assertFalse(state.tracker.dense_traffic)
        image = np.zeros((719, 1279, 3), np.uint8)
        objects = {1: ("car", (0.82, 0.4, 0.92, 0.5)), 2: ("car", (0.06, 0.1, 0.12, 0.2)),
                   3: ("truck", (0.18, 0.1, 0.25, 0.2)), 4: ("bicycle", BOX)}
        pixels, crop = dense.select(image, objects, state)
        self.assertTrue(np.shares_memory(pixels, image))
        self.assertEqual(pixels.shape, (449, 799, 3))
        self.assertEqual(crop.targets, {1})
        box = objects[1][1]
        det = ("Sedan", 0.94, relative(box, crop.bounds))
        boxes = {k: b for k, (_, b) in objects.items()}
        self.assertAlmostEqual(crop.matches(boxes, [det])[1].overlap, 1)
        self.assertEqual(crop.matches(boxes | {4: box}, [det]), {})
        self.assertEqual(crop.matches(boxes, [det, det]), {})

    def test_edge_detections_compete_but_cannot_vote_or_escape_the_crop(self):
        crop = dense.Crop((0.25, 0.25, 0.75, 0.75), frozenset({1}))
        box = {1: (0.26, 0.4, 0.4, 0.5)}
        good = ("sedan", 0.9, (0.02, 0.3, 0.3, 0.5))
        clipped = ("van", 0.95, (0.0, 0.3, 0.3, 0.5))
        self.assertEqual(crop.matches(box, [good])[1].study_class, "LV")
        self.assertEqual(crop.matches(box, [clipped]), {})
        self.assertEqual(crop.matches(box, [good, clipped]), {})
        for value in (-0.01, False, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                crop.matches(box, [("sedan", 0.9, (value, 0.3, 0.3, 0.5))])


def analyze(frame, detector, tracker, ids, session):
    bottom = 0.449 + frame.frame_id * 0.008
    rows = [dict(label="car", confidence=0.94, box=[0.4, bottom - 0.1, 0.5, bottom])]
    result = tracker.update(rows, frame.frame_id, frame.timestamp, ids)
    objects = [dict(row, observed=True, track_id=f"{session}:{row['track_id']}") for row in result["objects"]]
    return SimpleNamespace(metadata=dict(
        session_id=session, frame_id=frame.frame_id, objects=objects,
        tracking=dict(ended_ids=[f"{session}:{key}" for key in result["ended_ids"]]),
    ))


class DenseWorkerTests(unittest.TestCase):
    def make_engine(self, *, crop_class="sedan", confidence=0.95, primary=(80_000, 600_000)):
        example = fixture.FieldWorkerTests()
        example.setUp()
        self.addCleanup(example.doCleanups)
        self.addCleanup(example.tearDown)
        example.engine.analyze = analyze
        predict = example.gpu.predict

        def sparse(frame):
            detections = predict(frame)
            if frame.width == 32:
                return detections if frame.elapsed_us in primary else []
            self.assertEqual((frame.width, frame.height), (20, 15))
            bounds = (6 / 32, 4 / 24, 26 / 32, 19 / 24)
            return [(crop_class, confidence, relative(box, bounds)) for _, _, box in detections]

        example.gpu.predict = sparse
        return example

    @staticmethod
    def process(example, length=16, seq=0, scene=SCENE, **changes):
        request = example.request(length=length, seq=seq, scene_profile=scene, checkpoint_enabled=True,
                                  movement=movement(), **changes)
        return json.loads(json.dumps(example.engine.process(request)))

    def test_recovers_unresolved_crossing_and_movement_without_moving_tracks(self):
        prod, test = self.make_engine(), self.make_engine()
        a, b = self.process(prod, scene=None), self.process(test)
        self.assertEqual(b["policy_id"], dense.POLICY)
        self.assertNotEqual(a["policy_sha256"], b["policy_sha256"])
        self.assertEqual(a["checkpoint"]["motion"], b["checkpoint"]["motion"])
        self.assertNotIn("dense_crop_targets", a["telemetry"])
        self.assertEqual(b["telemetry"]["dense_crop_targets"], b["telemetry"]["coverage_samples"])
        primary = [row[2] for row in prod.gpu.transactions]
        tested = [row[2] for row in test.gpu.transactions]
        self.assertEqual(tested, sorted(set(tested)))
        self.assertEqual([stamp for stamp in tested if stamp in primary], primary)
        self.assertLessEqual(len(tested) - len(primary), 3)
        self.assertEqual(b["tracks_detail"][0]["reason"], "corroborated_field_views")
        for name in ("counts", "movement_counts", "crossing_counts"):
            self.assertEqual((a[name]["UNKNOWN"], b[name]["LV"]), (1, 1))
        for name in ("movements", "events", "gate_events"):
            self.assertEqual(a[name], [dict(row, study_class="UNKNOWN") for row in b[name]])

    def test_production_override_conflicts_weak_evidence_and_crop_only_views(self):
        for change in (dict(crop_class="van"), dict(crop_class="truck"), dict(crop_class="other"),
                       dict(confidence=0.599), dict(primary=())):
            with self.subTest(change=change):
                out = self.process(self.make_engine(**change), length=21)
                self.assertEqual(out["counts"]["UNKNOWN"], 1)
        known = self.make_engine(crop_class="van", primary=(80_000, 320_000, 600_000))
        out = self.process(known)
        self.assertEqual(out["counts"]["LV"], 1)
        self.assertEqual(out["tracks_detail"][0]["reason"], "consistent_track_votes")

    def test_snapshot_restores_cadence_support_and_rejects_cross_profile_reuse(self):
        first, peer = self.make_engine(), self.make_engine()
        saved = self.process(first, length=8)["checkpoint"]
        continued = self.process(first, length=8, seq=1)
        restored = self.process(peer, length=8, seq=1, restore_checkpoint=saved)
        for row in (continued, restored):
            row.pop("telemetry")
        self.assertEqual(continued, restored)
        self.assertEqual(restored["crossing_counts"]["LV"], 1)
        with self.assertRaisesRegex(ValueError, "Checkpoint"):
            self.process(peer, length=8, seq=1, scene="coverage", restore_checkpoint=saved)


if __name__ == "__main__":
    unittest.main()
