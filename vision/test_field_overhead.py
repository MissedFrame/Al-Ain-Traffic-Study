"""No downloaded weights required. Exercise geometry, dispatch isolation and recovery."""
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch
from pathlib import Path
from datetime import timedelta
from tempfile import TemporaryDirectory
import numpy as np
import test_field_worker as fixture
from vision import field_overhead as aerial
from vision.field_coverage import review_row
from vision.field_state import CameraState, ORIGIN, counting_line
from study_classification.itc import validate_detail


class AerialDetectionTests(unittest.TestCase):
    def test_color_and_letterbox(self):
        image = np.empty((1080, 1920, 3), np.uint8)
        image[:] = (0, 128, 255)
        tensor, geometry = aerial.prepare(image)
        self.assertEqual(geometry, (1920, 1080, 640, 360, 0, 140))
        self.assertEqual(tensor.shape, (1, 3, 640, 640))
        np.testing.assert_allclose(tensor[0, :, 141, 200], [1, 128/255, 0], atol=1e-6)
        np.testing.assert_allclose(tensor[0, :, 10, 200], [114/255]*3, atol=1e-6)

    def test_all_intensities_match_original_fp32_blob(self):
        import cv2
        tile = np.arange(640 * 640 * 3, dtype=np.uint8).reshape(640, 640, 3)
        expected = cv2.dnn.blobFromImage(tile, scalefactor=1 / 255, swapRB=True)
        actual, _ = aerial.prepare(tile)
        self.assertTrue(actual.flags.c_contiguous)
        np.testing.assert_array_equal(actual, expected)

    def test_each_pinned_visdrone_plane_uses_tracker_families_without_coco_offsets(self):
        # The verified EdgeFirst graph advertises this ten-plane order in
        # both its labels and dataset metadata. There is no objectness plane.
        categories = (("pedestrian", "person"), ("people", None), ("bicycle", "bicycle"),
                      ("car", "car"), ("van", "car"), ("truck", "truck"), ("tricycle", None),
                      ("awning-tricycle", None), ("bus", "bus"), ("motor", "motorcycle"))
        for index, (source, expected) in enumerate(categories):
            with self.subTest(source=source):
                value = np.zeros((1, 14, 8400), dtype=np.float32)
                value[0, :4, 0] = .5, .5, .2, .1
                value[0, 4 + index, 0] = .9
                rows = aerial.decode(value, (640, 640, 640, 640, 0, 0))
                self.assertEqual([row.label for row in rows], [] if expected is None else [expected])

    def test_decode_and_cross_label_family_suppression(self):
        geom = (1920, 1080, 640, 360, 0, 140)
        value = np.zeros((1, 14, 8400), dtype=np.float32)
        for i, (cls, score, x, y) in enumerate([
            (3, .8, .5, .5), (4, .9, .5, .5), (9, .7, .15, .5),
            (6, .98, .3, .5), (7, .88, .7, .5), (3, .1, .2, .5),
            (5, .9, .12, .05), (8, .8, .99, .4),
        ]):
            value[0, :4, i] = x, y, .1, .05
            value[0, 4 + cls, i] = score
        rows = aerial.decode(value, geom)
        self.assertEqual([d.label for d in rows], ["car", "bus", "motorcycle"])
        self.assertEqual([d.category for d in rows], ["van", "bus", "motorcycle"])
        self.assertAlmostEqual(rows[0].conf, .9)
        np.testing.assert_allclose([rows[0].x, rows[0].y, rows[0].w, rows[0].h], [864,492,192,96])
        self.assertEqual(rows[1].x + rows[1].w, 1920)

    def test_bad_outputs_or_missing_bytes_fail_closed(self):
        for value in (np.zeros((1,84,8400)), np.full((1,14,8400), np.nan, dtype=np.float32)):
            with self.assertRaises(ValueError):
                aerial.decode(value, (1,1,1,1,0,0))
        with TemporaryDirectory() as temp:
            p = Path(temp)/"bad.onnx"
            with self.assertRaises(ValueError):
                aerial.verify(p)
            p.write_bytes(b"wrong")
            with self.assertRaises(ValueError):
                aerial.verify(p)

    def test_sparse_anchor_indices_preserve_score_floor_and_class_ties(self):
        geom = (640, 640, 640, 640, 0, 0)
        value = np.zeros((1, 14, 8400), dtype=np.float32)
        self.assertEqual(aerial.decode(value, geom), [])
        value[0, :4, -1] = .2, .5, .1, .1
        value[0, 7:10, -1] = aerial.MIN_SCORE
        value[0, :4, 4070] = .7, .5, .1, .1
        value[0, 9, 4070] = np.nextafter(np.float32(aerial.MIN_SCORE), np.float32(0))
        self.assertEqual([d.label for d in aerial.decode(value, geom)], ["car"])

    def test_per_camera_model_and_checkpoint_provenance(self):
        f = fixture.FieldWorkerTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.addCleanup(f.tearDown)
        f.engine.provenance = {"detector_sha256": "a"*64}
        class TestDetector:
            def ordered(self, source, telemetry):
                for item in source:
                    yield item, f.engine.detector
        with patch.object(aerial, "OverheadDetector", return_value=TestDetector()) as load:
            request = f.request(scene_profile="overhead", checkpoint_enabled=True)
            first = f.engine.process(request)
            self.assertEqual(first["profile"]["scene_profile"], "overhead")
            self.assertEqual(first["detector_sha256"], aerial.DIGEST)
            self.assertEqual(first["checkpoint"]["provenance"]["detector_sha256"], aerial.DIGEST)
            normal = f.engine.process(f.request(camera="cam02"))
            self.assertNotIn("scene_profile", normal["profile"])
            self.assertEqual(normal["detector_sha256"], "a"*64)
            nxt = f.engine.process(f.request(seq=1, scene_profile="overhead", checkpoint_enabled=True,
                                             restore_checkpoint=first["checkpoint"]))
            self.assertEqual(nxt["session_id"], first["session_id"])
            self.assertEqual(load.call_count, 1)
            with self.assertRaises(ValueError):
                f.engine.process(f.request(seq=1, scene_profile="dense", checkpoint_enabled=True,
                                           restore_checkpoint=first["checkpoint"]))


class ReviewEvidenceTests(unittest.TestCase):
    def test_consensus_survives_worker_restart_and_later_dissent_revises_the_count(self):
        f = fixture.FieldWorkerTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.addCleanup(f.tearDown)
        f.gpu.predict = lambda frame: []
        options = dict(scene_profile="overhead_consensus", checkpoint_enabled=True)

        def ordered(source, telemetry):
            for frame in source:
                yield frame, f.engine.detector

        def categories(metadata, prediction, shape):
            for obj in metadata["objects"]:
                obj["_visdrone"] = "car" if metadata["frame_id"] <= 36 else "van"

        f.engine.overhead = NS(ordered=ordered)
        with patch.object(aerial, "attach_categories", side_effect=categories):
            first = f.engine.process(f.request(length=32, **options))
            self.assertEqual(first["crossing_counts"]["LV"], 1)
            self.assertEqual(first["tracks_detail"][0]["reason"], "visdrone_consensus")
            f.engine.cameras.clear()
            second = f.engine.process(f.request(length=4, seq=1, restore_checkpoint=first["checkpoint"], **options))
            self.assertEqual(second["session_id"], first["session_id"])
            self.assertEqual(second["crossing_counts"]["LV"], 1)
            third = f.engine.process(f.request(length=4, seq=2, restore_checkpoint=second["checkpoint"], **options))
            self.assertEqual(third["crossings"], 1)
            self.assertEqual(third["crossing_counts"]["UNKNOWN"], 1)
            self.assertNotIn("class_evidence", third["tracks_detail"][0])
            for segment in (first, second, third):
                row = segment["tracks_detail"][0]
                detail = validate_detail(row, row["study_class"], row["supporting_views"])
                self.assertEqual(detail["itc_auto"], "UNKNOWN")

    def test_consensus_requires_independent_visdrone_evidence_and_no_uvh_matches(self):
        for category, expected in (("car", "LV"), ("motorcycle", "MC"), ("van", None),
                                   ("truck", None), ("bus", None)):
            row = self.row() | dict(label=category, label_consistent=True)
            row["uvh_evidence"]["base_reason"] = "no_matched_views"
            item = dict(confidence=.85, box=[.2,.3,.45,.45], _visdrone=category)
            for frame in (1, 2, 6, 11, 16, 21):
                aerial.observe_category(row, item, frame, 40_000*(frame-1), consensus=True)
            self.assertIsNone(aerial.consensus_decision(row))
            aerial.observe_category(row, item, 26, 1_000_000, consensus=True)
            outcome = aerial.consensus_decision(row)
            self.assertEqual(outcome, (expected, "visdrone_consensus", 6) if expected else None)
            for change in (dict(unmatched=3), dict(veto="supplemental_conflict"), dict(primary=2, unmatched=3)):
                self.assertIsNone(aerial.consensus_decision(row | {"uvh_evidence":row["uvh_evidence"] | change}))
            self.assertIsNone(aerial.consensus_decision(row | {"label_consistent":False}))
            aerial.observe_category(row, item | {"_visdrone":None}, 27, 1_040_000, consensus=True)
            self.assertIsNone(aerial.consensus_decision(row))

    def test_consensus_revises_crossing_totals_and_withdraws_between_uvh_samples(self):
        for profile in ("overhead", "overhead_consensus"):
            state = CameraState("cam", "epoch", counting_line([0,.5,1,.5]), {"scene_profile":profile})
            segment = state.segment()
            def observe(fid, elapsed, category):
                bottom = .45 if fid <= 2 else .55
                obj = dict(track_id=f"{state.session}:1", label="car", observed=True, confirmed=True,
                           box=[.3,bottom-.3,.6,bottom], confidence=.82, _visdrone=category)
                metadata = dict(frame_id=fid, session_id=state.session, objects=[obj], tracking=dict(ended_ids=[]))
                return segment.observe(metadata, ORIGIN+timedelta(microseconds=elapsed), elapsed)
            for fid in range(1, 6):
                elapsed = (fid-1)*250_000
                boxes = observe(fid, elapsed, "car")
                segment.score(NS(epoch=state.session, frame_id=fid, elapsed_us=elapsed, objects=boxes), [])
            data = segment.result()
            self.assertEqual(data["crossings"], 1)
            if profile == "overhead":
                self.assertEqual(data["counts"]["UNKNOWN"], 1)
                continue
            self.assertEqual(data["crossing_counts"]["LV"], 1)
            self.assertEqual(data["tracks_detail"][0]["class_evidence"]["category"], "car")
            self.assertEqual(data["policy_id"], aerial.CONSENSUS_POLICY)
            aerial.validate_category(state.active[1], state)
            with self.assertRaises(ValueError):
                aerial.validate_category(state.active[1] | {"study_class":"MC"}, state)
            self.assertIsNone(observe(6, 1_020_000, "van"))
            self.assertEqual(state.crossings["UNKNOWN"], 1)
            self.assertEqual(state.counts["LV"], 0)
            self.assertEqual(segment.result()["events"][0]["study_class"], "UNKNOWN")

    def row(self):
        return dict(first_frame=1, last_frame=26, track_id=1, study_class="UNKNOWN", reason="no_matched_views",
                    supporting_views=0, uvh_evidence=dict(primary=3, extra=1, unmatched=4))

    def test_exact_projection_preserves_van_without_promoting_tracker_family(self):
        det = NS(x=20, y=30, w=25, h=15, conf=.81, label="car", category="van")
        prediction = NS(detected=NS(detections=[det]))
        item = dict(observed=True, confirmed=True, confidence=.81, label="car", box=[.2,.3,.45,.45])
        peer = item | dict(box=[.2,.3,.45,.46])
        aerial.attach_categories({"objects":[item, peer]}, prediction, (100,100,3))
        self.assertEqual(item["_visdrone"], "van")
        self.assertEqual(item["label"], "car")
        self.assertNotIn("_visdrone", peer)
        prediction.detected.detections.append(det)
        aerial.attach_categories({"objects":[item]}, prediction, (100,100,3))
        self.assertIsNone(item["_visdrone"])

    def test_near_tie_preserves_detection_but_has_no_advisory_category(self):
        t = np.zeros((1, 14, 8400), dtype=np.float32)
        t[0, :4, 0] = .5, .5, .2, .1
        t[0, 7:9, 0] = .8, .86
        det, = aerial.decode(t, (640,640,640,640,0,0))
        self.assertEqual(det.label, "car")
        self.assertIsNone(det.category)

    def test_only_separated_quality_observations_of_unmatched_tracks_offer_hints(self):
        row = self.row()
        item = dict(confidence=.81, box=[.2,.3,.45,.45], _visdrone="van")
        for frame in (1,2,6,11):
            aerial.observe_category(row, item, frame, 40_000 * (frame-1))
        self.assertNotIn("review_hint", review_row(row))
        for bad in (dict(confidence=.64), dict(box=[0,.3,.45,.45])):
            aerial.observe_category(row, item | bad, 16, 600_000)
            self.assertNotIn("review_hint", review_row(row))
        aerial.observe_category(row, item | dict(confidence=.76), 16, 600_000)
        result = review_row(row)
        self.assertEqual(result["review_hint"], dict(source="visdrone", category="van", views=4,
                         first_frame=1, last_frame=16, min_confidence=.76, span_us=600_000))
        self.assertEqual(result["study_class"], "UNKNOWN")
        self.assertNotIn("_visdrone", result)
        self.assertNotIn("review_hint", review_row(row | dict(study_class="LV")))
        for change in (dict(unmatched=3), dict(veto="supplemental_conflict")):
            self.assertNotIn("review_hint", review_row(row | {"uvh_evidence":row["uvh_evidence"] | change}))
        aerial.observe_category(row, item | {"_visdrone":"car"}, 21, 800_000)
        aerial.observe_category(row, item, 26, 1_000_000)
        self.assertNotIn("review_hint", review_row(row))

    def test_restored_evidence_checks_profile_and_boundaries(self):
        state = NS(survey={"scene_profile":"overhead"}, frame_id=26, last_us=1_000_000)
        row = self.row()
        for frame in (1,8,16):
            aerial.observe_category(row, dict(confidence=.81, box=[.2,.3,.45,.45], _visdrone="car"),
                                    frame, 40_000*(frame-1))
        aerial.validate_category(row, state)
        for change in (dict(views=True), dict(views=5), dict(category="LV"), dict(min_confidence=.6499),
                       dict(first_frame=0), dict(last_us=1_200_000), dict(last_frame=27), dict(label="LV")):
            with self.assertRaises(ValueError):
                aerial.validate_category(row | {"_visdrone":row["_visdrone"] | change}, state)
        with self.assertRaises(ValueError):
            aerial.validate_category(row, NS(survey={}))
