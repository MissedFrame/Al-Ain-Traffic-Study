import copy
import unittest

from study_classification.field_three_wheeler import (
    BODY,
    LABEL,
    POLICY,
    RAW,
    WEIGHTS,
    apply_three_wheelers,
    candidates,
    decision,
)


class ThreeWheelerTest(unittest.TestCase):
    def setUp(self):
        self.track = dict(track_id=1, study_class="UNKNOWN", reason="unmapped_vehicle_type", first_frame=1)
        self.views = [
            dict(frame=f, us=f * 40_000, body=BODY, score=0.93, margin=0.80, cover=0.12, quality=0.7)
            for f in (1, 6, 11)
        ]
        self.matches = [
            dict(track=1, frame=v["frame"], us=v["us"], raw=RAW, confidence=0.92, overlap=0.75)
            for v in self.views
        ]
        self.row = dict(track=1, trial="UNKNOWN", reason="insufficient_evidence", body=BODY, views=self.views)
        self.report = dict(tracks=[self.row], policy="previous", source="sha", session="test")
        self.result = dict(
            source_info=dict(sha256="sha"),
            session_id="test",
            frames=12,
            tracks_detail=[self.track],
            events=[dict(track_id=1, elapsed_us=250_000)],
        )
        self.proof = dict(
            source="sha",
            session="test",
            frames=12,
            policy=POLICY,
            weights=WEIGHTS,
            device="cpu",
            matches=self.matches,
        )

    def evaluate(self, times=(250_000,)):
        return decision(self.track, self.row, self.views, self.matches, times)

    def test_separate_class_and_event_preserve_input(self):
        before = copy.deepcopy(self.report)
        new = apply_three_wheelers(self.result, self.report, self.report, self.proof)
        self.assertEqual(self.report, before)
        self.assertEqual(new["events"], [dict(track_id=1, elapsed_us=250_000, trial=LABEL)])
        self.assertEqual(new["trial_counts"][LABEL], 1)
        self.assertEqual(new["trial_crossing_counts"][LABEL], 1)
        self.assertEqual(new["trial_counts"]["MC"], 0)
        self.assertEqual(new["tracks"][0]["pre_3w"], "UNKNOWN")
        self.assertEqual(new["tracks"][0]["reason"], "three_wheeler_consensus")

    def test_preserve_existing_class(self):
        self.row["trial"] = "MC"
        self.assertEqual(candidates(self.result, self.report, self.report), {})
        self.proof["matches"] = []
        report = apply_three_wheelers(self.result, self.report, self.report, self.proof)
        self.assertEqual(report["events"][0]["trial"], "MC")
        self.assertEqual(report["trial_counts"][LABEL], 0)

    def test_bus_and_motorcycle_conflict(self):
        for raw in ["Bus", "Two-wheeler"]:
            self.matches[1]["raw"] = raw
            self.assertEqual(self.evaluate(), "competing_detector_label")
        self.matches[1]["raw"] = RAW
        self.views[0]["body"] = "bus"
        self.assertEqual(self.evaluate(), "competing_body")

    def test_single_detection_requires_strong_body_and_precise_box(self):
        for hit in self.matches[1:]:
            hit.update(raw=None, confidence=0.0, overlap=0.0)
        self.assertEqual(self.evaluate(), "three_wheeler_strong_body")
        self.matches[0]["overlap"] = 0.6
        self.assertEqual(self.evaluate(), "limited_support")
        self.matches[0]["confidence"] = 0.45
        self.assertEqual(self.evaluate(), "no_corroboration")

    def test_gap_needs_repeated_evidence_close_to_every_crossing(self):
        self.row["reason"] = "possible_id_switch"
        self.assertEqual(self.evaluate(), "three_wheeler_consensus")
        self.assertEqual(self.evaluate([250_000, 1_100_000]), "ambiguous_track")
        self.assertEqual(self.evaluate([2_000_000]), "missing_near_crossing")
        self.matches[-1]["confidence"] = 0.3
        self.assertEqual(self.evaluate(), "ambiguous_track")

    def test_same_view_agreement_required(self):
        self.views[0].update(body="car", score=0.30)
        for hit in self.matches[1:]:
            hit["confidence"] = 0.35
        self.assertEqual(self.evaluate(), "no_shared_view")

    def test_duplicate_or_misaligned_views_rejected(self):
        self.matches[0]["frame"] = 2
        with self.assertRaises(ValueError):
            self.evaluate()
        self.matches[0] = self.matches[1]
        self.views[0] = self.views[1]
        with self.assertRaises(ValueError):
            self.evaluate()

    def test_line_support_must_be_distinct_and_local(self):
        def select(view):
            return candidates(self.result, self.report, self.report, {1: [view]})[1]

        extra = dict(self.views[1], track=1, frame=8, us=320_000)
        self.assertEqual([v["frame"] for v in select(extra)], [1, 6, 8, 11])
        self.assertEqual(select(dict(extra, frame=7, us=280_000)), self.views)
        self.assertEqual(select(dict(extra, cover=0.36)), self.views)
        with self.assertRaises(ValueError):
            select(dict(extra, us=900_000))
        with self.assertRaises(ValueError):
            select(dict(extra, track=2))

    def test_mixed_sources_and_missing_evidence_rejected(self):
        for diff in (dict(source="other"), dict(weights="bad"), dict(matches=[]), dict(frames=13)):
            with self.assertRaises(ValueError):
                apply_three_wheelers(self.result, self.report, self.report, dict(self.proof, **diff))
        with self.assertRaises(ValueError):
            candidates(self.result, self.report, dict(self.report, session="wrong"))
