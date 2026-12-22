"""Check the production hot path against a scalar Kalman reference."""
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
import unittest

import numpy as np
from vision.motion_tracker import MotionTracker, _correction_matrices, _position_inverse, _prediction_matrices


class ExactMatrixTests(unittest.TestCase):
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
