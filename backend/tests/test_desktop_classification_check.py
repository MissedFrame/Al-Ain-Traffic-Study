"""A paired replay must fail on geometry, timing or known-label drift."""
from copy import deepcopy
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import patch


class ClassificationCheckTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scripts = Path(__file__).resolve().parents[2] / "scripts"
        with patch.object(sys, "path", [str(scripts), *sys.path]):
            helpers = runpy.run_path(str(scripts / "desktop-classification-check.py"))
        cls.compare = staticmethod(helpers["compare"])
        cls.measure = staticmethod(helpers["measure"])

    @staticmethod
    def segment(seq=0, label="UNKNOWN", session="first", dense=False):
        result = dict(
            profile={"batch_size": 1}, session_id=session, frames=50, session_frames=50 * (seq + 1),
            detector_sha256="detector", model_sha256="classifier", software_sha256="software",
            tracks=1, crossings=1, movement_config={}, movement_quality={}, uvh_samples=20,
            gate_events=[], movements=[], telemetry={"wall_ms": 1500},
            events=[] if seq else [dict(track_id=7, crossing_index=1, frame_after=30, study_class=label)],
            tracks_detail=[dict(track_id=7, first_frame=10, last_frame=50 * (seq + 1),
                                last_box=[0, 0, .25, .25], study_class=label, reason="production")],
        )
        if dense:
            result["profile"]["scene_profile"] = "dense_recovery"
            result.update(policy_id="uvh26_dense_recovery_v1", uvh_samples=24)
            result["telemetry"].update(coverage_samples=4, dense_crop_targets=12)
            result["tracks_detail"][0]["reason"] = "corroborated_field_views"
        return dict(state="done", camera="cam05", sha=f"sha-{seq}", epoch="a", seq=seq, line=[0,0,1,1], result=result)

    def test_precision_trial_checks_policy_and_reports_supplemental_work(self):
        before = self.segment()
        trial = self.segment(dense=True)
        result = trial["result"]
        result["profile"]["scene_profile"] = "hsr_precision"
        with self.assertRaises(AssertionError):
            self.compare([before], [trial], "hsr_precision")
        result["policy_id"] = "uvh26_hsr_precision_v1"
        result["telemetry"].update(precision_repeats=2, precision_gate_targets=7, precision_priority_targets=8)
        summary = self.compare([before], [trial], "hsr_precision")["hsr_precision"]
        self.assertEqual((summary["repeat_flags"], summary["gate_targets"], summary["priority_targets"]), (2, 7, 8))

    def test_parallel_requires_all_original_votes_and_trajectories(self):
        old = self.segment(label="HV")
        old["result"].update(policy_id="uvh26_live_query_aware_v3", policy_sha256="base")
        new = deepcopy(old)
        new["result"]["profile"]["scene_profile"] = "parallel_precision"
        new["result"]["telemetry"].update(detector_prefetch_frames=49, detector_ready_frames=41)
        result = self.compare([old], [new], "parallel_precision")
        self.assertEqual(result["parallel_precision"]["prefetched"], 49)
        self.assertEqual(result["parallel_precision"]["ready_frames"], 41)
        for k, value in (("policy_sha256", "changed"), ("uvh_samples", 21)):
            bad = deepcopy(new)
            bad["result"][k] = value
            with self.assertRaises(AssertionError):
                self.compare([old], [bad], "parallel_precision")
        new["result"]["tracks_detail"][0]["reason"] = "weak"
        with self.assertRaises(AssertionError):
            self.compare([old], [new], "parallel_precision")

    def test_later_labels_update_previous_crossings_without_merging_sessions(self):
        old = [self.segment(), self.segment(1)]
        new = [self.segment(dense=True), self.segment(1, "MC", dense=True)]
        summary = self.compare(old, new)
        self.assertEqual(summary["dense_recovery"]["crossing_classes"], {"MC": 1})
        self.assertEqual(summary["dense_recovery"]["tracks"], 1)
        self.assertEqual(len(summary["recovered"]), 1)
        other = self.segment(session="second", dense=True)
        self.assertEqual(self.measure(new + [other])["crossing_classes"], {"MC": 1, "UNKNOWN": 1})

    def test_replay_refuses_changed_source_timing_boxes_labels_or_sample_schedule(self):
        old = self.segment(label="HV")
        new = self.segment(label="HV", dense=True)
        self.compare([old], [new])
        for path, value in [
            (("sha",), "different"), (("result", "tracks_detail", 0, "last_box"), [0,0,.5,.5]),
            (("result", "events", 0, "frame_after"), 31), (("result", "uvh_samples"), 25),
            (("result", "tracks_detail", 0, "study_class"), "UNKNOWN"),
            (("result", "events", 0, "study_class"), "LV"),
        ]:
            candidate = deepcopy(new)
            row = candidate
            for key in path[:-1]:
                row = row[key]
            row[path[-1]] = value
            with self.subTest(path=path), self.assertRaises(AssertionError):
                self.compare([old], [candidate])
