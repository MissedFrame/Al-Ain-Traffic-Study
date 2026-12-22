"""Guard the boundaries of the matched ten-camera throughput and classification comparison."""
from copy import deepcopy
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import patch


class FieldPrecisionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scripts = Path(__file__).resolve().parents[2] / "scripts"
        with patch.object(sys, "path", [str(scripts), *sys.path]):
            cls.fn = runpy.run_path(str(scripts / "field-precision-check.py"))
            cls.detector = runpy.run_path(str(scripts.parent / "vision/field_overhead.py"))["DIGEST"]

    @staticmethod
    def segment(camera="cam01"):
        data = dict(profile={"requests": 3, "batch_size": 1}, session_id="first", frames=12,
                    session_frames=12, tracks=1, crossings=2, model_sha256="classification",
                    software_sha256="build", policy_id="original", policy_sha256="old",
                    detector_sha256="detector", movement_quality={}, movement_config={},
                    tracks_detail=[dict(track_id=2, study_class="UNKNOWN", reason="unsampled")],
                    events=[dict(track_id=2, study_class="UNKNOWN", crossing_index=i) for i in (1, 2)],
                    gate_events=[], movements=[], uvh_samples=5, telemetry=dict(wall_ms=600))
        return dict(state="done", camera=camera, sha="abc", epoch="a", seq=0, line=[0,0,1,1], result=data)

    def samples(self):
        old = {camera: [self.segment(camera)] for camera in self.fn["PROFILES"]}
        new = deepcopy(old)
        for camera, profile in self.fn["PROFILES"].items():
            out = new[camera][0]["result"]
            out["profile"]["scene_profile"] = profile
            out["telemetry"].update(detector_prefetch_frames=11, detector_ready_frames=7,
                                    wall_ms=300 if camera != "cam08" else 1300)
            if profile == "overhead_precision":
                out.update(policy_id="uvh26_field_coverage_v1", detector_sha256=self.detector)
                out["telemetry"].update(overhead_tile_passes=24, overhead_base_vehicles=6, overhead_tile_added=1)
            if profile == "dense_precision":
                out.update(policy_id="uvh26_dense_precision_v1")
        return old, new

    def test_live_baseline_and_missing_telemetry_are_not_mistaken_for_replay_measurements(self):
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            for name in ("dashboard.json", "pilot-hsr.zip", "verified.json"):
                (home / name).touch()
            with self.assertRaisesRegex(ValueError, "archive replay"):
                self.fn["load_replay"](home)
        old, new = self.samples()
        self.assertIsNone(self.fn["diagnosis"](old["cam01"])["detector_wait_seconds"])
        new["cam01"][0]["result"]["telemetry"]["detector_wait_ms"] = 400
        self.assertEqual(self.fn["diagnosis"](new["cam01"])["detector_wait_seconds"], .4)

    def test_matches_twice_and_uses_frame_weighted_rates(self):
        old, new = self.samples()
        report = self.fn["compare"](old, new)
        self.assertEqual(report["production"]["worker_fps"], 20)
        self.assertEqual(report["trial"]["worker_fps"], 30)
        self.assertEqual(report["trial"]["crossing_classes"], {"UNKNOWN": 20})
        self.assertEqual(report["groups"]["parallel_precision"]["speed_change_pct"], 100)
        self.assertEqual(report["cameras"]["cam08"]["supplemental_candidates"], 1)
        self.assertEqual(report["cameras"]["cam05"]["diagnosis"]["trial"]["unique_unknown_crossing_tracks"], 1)

    def test_production_replay_must_equal_original_even_when_timing_differs(self):
        a = self.segment()
        b = deepcopy(a)
        b["result"]["telemetry"]["wall_ms"] = 1250
        check = self.fn["helpers"]["compare"]
        self.assertEqual(check([a], [b], None)["production_replay"]["worker_seconds"], 1.25)
        b["result"]["events"][0]["crossing_index"] = 4
        with self.assertRaises(AssertionError):
            check([a], [b], None)

    def test_check_rejects_mismatched_tiles_images_and_missing_prefetch(self):
        for camera, key in (("cam08", "overhead_tile_passes"), ("cam01", "detector_prefetch_frames"),
                            ("cam08", "sha"), ("cam05", "sha")):
            old, new = self.samples()
            row = new[camera][0]
            if key == "sha":
                row["sha"] = "other"
            else:
                row["result"]["telemetry"][key] -= 1
            with self.subTest(camera=camera, key=key), self.assertRaises(AssertionError):
                self.fn["compare"](old, new)

    def test_final_decision_resolves_previous_crossings_in_same_session_only(self):
        a = self.segment()
        b, c = deepcopy(a), deepcopy(a)
        b["result"].update(events=[], tracks_detail=[dict(track_id=2, study_class="LV")])
        c["result"]["session_id"] = "second"
        result = self.fn["diagnosis"]([a, b, c])
        self.assertEqual(result["unique_crossing_tracks"], 2)
        self.assertEqual(result["unknown_crossing_reasons"], {"unsampled": 2})
        self.assertEqual(result["unknown_track_reasons"], {"unsampled": 1})
