"""Regression checks for the loopback-only endurance harness."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(HERE), *sys.path]):
    from simulation_endurance import CAMERAS, DAY, check_startup, verdict
    from verify_simulated_archive import CyclicMatch, picture_hash


class EnduranceControlTests(unittest.TestCase):
    def setUp(self):
        cameras = dict.fromkeys(CAMERAS, {})
        self.assessment = dict(source="simulation", physical_confirmed=False, cameras=cameras, capture_passed=True)
        self.watch = dict(self.assessment, duration_met=True, requested_seconds=DAY, duration_seconds=DAY,
                          interrupted=False)
        self.media = dict(cameras=cameras, passed=True)

    def test_discontinuities_before_the_first_sample_abort_the_trial(self):
        rows = [dict(camera_id=cid, gaps=0, restarts=0, callback_errors=0) for cid in CAMERAS]
        check_startup(dict(cameras=rows))
        for key in ("gaps", "restarts", "callback_errors"):
            rows[-1][key] = 1
            with self.subTest(key=key), self.assertRaisesRegex(RuntimeError, "cam08"):
                check_startup(dict(cameras=rows))
            rows[-1][key] = 0

    def test_preview_failure_is_not_an_archive_failure(self):
        result = verdict(self.watch, dict(self.assessment, capture_passed=False), self.media, DAY)
        self.assertTrue(result["main_recording_passed"])
        self.assertFalse(result["simulated_24h_passed"])

    def test_short_or_interrupted_runs_do_not_pass_a_day(self):
        for invalid in (dict(duration_seconds=DAY-.1), dict(interrupted=True), dict(duration_met=False)):
            self.assertFalse(verdict(dict(self.watch, **invalid), self.assessment, self.media, DAY)["simulated_24h_passed"])
        short = dict(self.watch, duration_seconds=150, requested_seconds=150)
        result = verdict(short, self.assessment, self.media, 150)
        self.assertTrue(result["simulation_passed"])
        self.assertFalse(result["simulated_24h_passed"])

    def test_all_eight_sources_and_media_must_pass(self):
        result = verdict(self.watch, self.assessment, self.media, DAY)
        self.assertTrue(result["simulated_24h_passed"])
        self.assertFalse(result["physical_qualification"])
        self.assertFalse(verdict(self.watch, self.assessment, dict(self.media, passed=False), DAY)["simulation_passed"])
        for invalid in (dict(cameras={}), dict(physical_confirmed=True), dict(source="private_network")):
            with self.assertRaises(ValueError):
                verdict(self.watch, dict(self.assessment, **invalid), self.media, DAY)

    def test_alignment_handles_repeated_pictures_wrap_and_clip_boundaries(self):
        match = CyclicMatch([1, 2, 1, 3])
        match.add([1, 3])
        match.add([1, 2, 1])
        self.assertTrue(match.positions)
        match.add([1])
        self.assertFalse(match.positions)
        self.assertEqual(match.first_mismatch, 5)
        match.add([2, 1, 3])
        self.assertFalse(match.positions)

    def test_nal_checks_reject_truncation_and_ignore_nonpicture_metadata(self):
        picture = b"\x02\x65\x01"
        self.assertEqual(picture_hash(picture, 1), picture_hash(b"\x02\x06\x07" + picture, 1))
        for malformed in (b"\x00",b"\x02\x65"):
            with self.assertRaises(ValueError):
                picture_hash(malformed, 1)
