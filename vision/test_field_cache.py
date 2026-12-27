"""Check the production hot path against a scalar Kalman reference."""
from copy import deepcopy
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
import unittest

import numpy as np
from vision.motion_tracker import MotionTracker, _correction_matrices, _position_inverse, _prediction_matrices


class ExactMatrixTests(unittest.TestCase):
    def test_batch_prediction_and_correction_are_exact_for_each_track(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        rng = np.random.default_rng(2034)
        tracker = MotionTracker()
        for size, mixed_clock in ((1, False), (8, False), (83, False), (32, True)):
            with self.subTest(size=size, mixed_clock=mixed_clock):
                batch = []
                for i in range(size):
                    basis = rng.normal(size=(8, 8))
                    dt = 40 + (i if mixed_clock else 0)
                    batch.append(SimpleNamespace(
                        state_time=now - timedelta(milliseconds=dt),
                        state=rng.normal(size=8), covariance=basis @ basis.T,
                    ))
                scalar = deepcopy(batch)
                tracker._predict_tracks(batch, now)
                for track, ref in zip(batch, scalar, strict=True):
                    tracker._predict(ref, now)
                    np.testing.assert_array_equal(track.state, ref.state)
                    np.testing.assert_array_equal(track.covariance, ref.covariance)
                    self.assertEqual(track.state_time, now)
                measurements = list(rng.random((size, 4)))
                tracker._correct_tracks(batch, measurements, now)
                for track, ref, z in zip(batch, scalar, measurements, strict=True):
                    tracker._correct(ref, z, now)
                    np.testing.assert_array_equal(track.state, ref.state)
                    np.testing.assert_array_equal(track.covariance, ref.covariance)
                    self.assertEqual((track.last_seen_time, track.state_time), (now, now))
                positions = np.asarray([t.covariance[:2, :2] for t in batch])
                np.testing.assert_array_equal(
                    np.linalg.pinv(positions + np.eye(2) * .012**2),
                    [_position_inverse(p.tobytes()) for p in positions],
                )

    def test_factorizations_match_reference_and_do_not_alias_tracks(self):
        rng = np.random.default_rng(58)
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        observation = np.zeros((4, 8))
        observation[:, :4] = np.eye(4)
        noise = np.diag([.012**2, .012**2, .02**2, .02**2])
        for _ in range(100):
            basis = rng.normal(size=(8, 8))
            P = basis @ basis.T
            delta = rng.random(4)
            x = rng.random(8)
            K = P @ observation.T @ np.linalg.inv(observation @ P @ observation.T + noise)
            updated = x + K @ (delta - observation @ x)
            updated[2:4] = np.maximum(updated[2:4], 1e-4)
            residual = np.eye(8) - K @ observation
            target = residual @ P @ residual.T + K @ noise @ K.T
            a, b = [SimpleNamespace(covariance=P.copy(), state=x.copy()) for _ in range(2)]
            for t in (a, b):
                MotionTracker._correct(t, delta, now)
                np.testing.assert_array_equal(t.state, updated)
                np.testing.assert_array_equal(t.covariance, target)
            a.covariance[:] = 0
            np.testing.assert_array_equal(b.covariance, target)
            inv = _position_inverse(P[:2, :2].tobytes())
            np.testing.assert_array_equal(inv, np.linalg.pinv(P[:2, :2]+noise[:2, :2]))
            self.assertFalse(inv.flags.writeable)

    def test_time_intervals_preserve_the_exact_transition_and_cache_is_bounded(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        tracker = MotionTracker()
        for i in range(250):
            dt = i/1000
            x, P = np.arange(8.), np.eye(8)
            t = SimpleNamespace(state=x, state_time=now-timedelta(milliseconds=i), covariance=P)
            tracker._predict(t, now)
            T = np.eye(8)
            T[:4, 4:] = np.eye(4)*dt
            Q = np.zeros((8, 8))
            for j, v in enumerate((.45**2,.45**2,.12**2,.12**2)):
                Q[j, j] = v*dt**4/4
                Q[j, j+4] = Q[j+4, j] = v*dt**3/2
                Q[j+4, j+4] = v*dt**2
            np.testing.assert_array_equal(t.state, T @ x)
            np.testing.assert_array_equal(t.covariance, T @ P @ T.T + Q)
        for cache in (_prediction_matrices, _position_inverse, _correction_matrices):
            self.assertLessEqual(cache.cache_info().maxsize, 1024)
