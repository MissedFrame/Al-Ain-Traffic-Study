"""Deterministic checkpoint parity using actual motion, line, gate and UVH vote state."""

import json
import unittest
from copy import deepcopy

import test_field_worker as fixture
from test_field_movement_worker import profile


class FieldResumeTests(unittest.TestCase):
    def new_engine(self):
        f = fixture.FieldWorkerTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.addCleanup(f.tearDown)
        return f

    def setUp(self):
        self.primary = self.new_engine()

    def run_segment(self, f, seq, **extra):
        options = dict(movement=profile(), checkpoint_enabled=True)
        request = f.request(seq=seq, **(options | extra))
        return json.loads(json.dumps(f.engine.process(request), allow_nan=False))

    def test_motion_gate_entry_votes_and_identifiers_survive_worker_exit(self):
        ref = self.primary
        head = self.run_segment(ref, 0)
        self.assertEqual(head["counts"]["UNKNOWN"], 1)
        self.assertEqual(head["movement_quality"]["pending_entries"], 1)
        saved = head["checkpoint"]
        self.assertEqual(len(saved["motion"][0]["covariance"]), 8)
        self.assertTrue(saved["votes"])
        self.assertTrue(saved["sides"])
        self.assertTrue(saved["movement"]["entries"])
        peer = self.new_engine()
        for seq in range(1, 4):
            expected = self.run_segment(ref, seq)
            obtained = self.run_segment(peer, seq, **({"restore_checkpoint": saved} if seq == 1 else {}))
            expected.pop("telemetry")
            obtained.pop("telemetry")
            self.assertEqual(obtained, expected)
            self.assertEqual(obtained["session_id"], head["session_id"])
            self.assertEqual(obtained["movement_counts"]["LV"], 1)
            self.assertEqual(obtained["crossing_counts"]["LV"], 1)
            self.assertEqual(obtained["tracks_detail"][0]["track_id"], 1)

    def test_unconfirmed_track_and_midline_state_survive(self):
        for length in (2, 6):
            with self.subTest(length=length):
                f = self.new_engine()
                first = self.run_segment(f, 0, length=length)
                reference = self.run_segment(f, 1, length=20-length)
                restored = self.run_segment(self.new_engine(), 1, length=20-length, restore_checkpoint=first["checkpoint"])
                reference.pop("telemetry")
                restored.pop("telemetry")
                self.assertEqual(restored, reference)

    def test_expired_tracks_do_not_reuse_an_id(self):
        self.run_segment(self.primary, 0)
        empty = self.run_segment(self.primary, 1, pixel=0, length=45)
        self.assertFalse(empty["checkpoint"]["motion"])
        second = self.run_segment(self.new_engine(), 2, restore_checkpoint=empty["checkpoint"])
        self.assertEqual(second["tracks_detail"][0]["track_id"], 2)

    def test_real_clock_gap_wins_over_restored_state(self):
        first = self.run_segment(self.primary, 0, started_at="2026-05-01T00:00:00Z")
        next_result = self.run_segment(self.new_engine(), 1, started_at="2026-05-01T00:00:08Z",
                                       restore_checkpoint=first["checkpoint"])
        self.assertNotEqual(first["session_id"], next_result["session_id"])
        self.assertEqual(next_result["session_break"], "clock_gap")
        self.assertEqual(next_result["session_frames"], next_result["frames"])

    def test_rejects_wrong_binding_version_and_invalid_state(self):
        snapshot = self.run_segment(self.primary, 0)["checkpoint"]
        peer = self.new_engine()
        for key, value in (
            ("camera", "cam02"), ("epoch", "different"), ("provenance", {"model_sha256": "new"}),
            ("version", 2), ("seq", 7), ("line", None), ("survey", {}), ("last_bucket", -2),
            ("vote_epoch", "other"), ("last_frame", 0), ("motion", snapshot["motion"]*2),
        ):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.run_segment(peer, 1, restore_checkpoint={**snapshot, key: value})
        invalid = deepcopy(snapshot)
        invalid["motion"][0]["covariance"] = [[0.0]]
        with self.assertRaisesRegex(ValueError, "Kalman"):
            self.run_segment(peer, 1, restore_checkpoint=invalid)
        invalid = deepcopy(snapshot)
        invalid["motion"][0]["box"] = [0.5, 0.1, 0.5, 0.9]
        with self.assertRaisesRegex(ValueError, "positive width"):
            self.run_segment(peer, 1, restore_checkpoint=invalid)
        with self.assertRaisesRegex(ValueError, "disabled"):
            self.run_segment(peer, 1, checkpoint_enabled=False, restore_checkpoint=snapshot)
        self.assertFalse(peer.engine.cameras)

    def test_disabled_profile_keeps_legacy_result(self):
        result = self.run_segment(self.primary, 0, checkpoint_enabled=False)
        self.assertNotIn("checkpoint", result)
