"""Deterministic tests for the camera simulator's clock and admission."""
from fractions import Fraction
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from worker import LatestFrameReader, WorkerError, build_parser, run_worker


class SimulatedCameraTests(unittest.TestCase):
    def test_live_tracker_flags_are_explicit_and_offline_profile_unchanged(self):
        args = build_parser().parse_args(['--simulate-live', __file__, '--session-id', 'test',
                                        '--live-continuity', '--live-divider', '.5', '0', '.5', '1'])
        self.assertTrue(args.live_continuity)
        self.assertEqual(args.live_divider, [.5, 0, .5, 1])
        settings = dict(source=__file__, weights=Path('unused'), session_id='test', max_fps=25, max_frames=1)
        for extra in [dict(live_continuity=True), dict(live_divider=args.live_divider)]:
            with self.assertRaisesRegex(WorkerError, 'live motion tracker'):
                run_worker(**settings, offline=True, **extra)
            with self.assertRaisesRegex(WorkerError, 'live motion tracker'):
                run_worker(**settings, simulate_live=True, offline=False, tracker_type='iou', **extra)
        with self.assertRaisesRegex(WorkerError, 'Live divider'):
            run_worker(**settings, simulate_live=True, offline=False, live_divider=[0, 0, 1, float('nan')])

    def decode(self, pts):
        stream = SimpleNamespace(thread_type=None)
        calls = []

        class Container:
            streams = SimpleNamespace(video=[stream])

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def decode(self, _):
                for p in pts:
                    yield SimpleNamespace(pts=p, time_base=Fraction(1, 25))

        def open_file(source, **kwargs):
            calls.append(kwargs['options'])
            return Container()

        reader = LatestFrameReader('example.mp4', offline=False, av_module=SimpleNamespace(open=open_file),
                                   source_epoch='test:camera', simulate_live=True)
        now = [10.]
        delays = []

        def wait(seconds):
            delays.append(round(seconds, 4))
            now[0] += seconds
            return False

        with patch.object(reader.stop_event, 'wait', wait), patch('worker.time.perf_counter', lambda: now[0]):
            reader._decode()
        self.assertEqual(calls, [dict(protocol_whitelist='file', enable_drefs='0')])
        self.assertTrue(reader.ended.is_set())
        return reader, delays

    def test_variable_pts_latest_only_and_clean_eof(self):
        reader, delays = self.decode([100, 101, 104])
        self.assertTrue(reader.errors.empty())
        self.assertEqual(delays, [.04, .12])
        self.assertEqual(reader.metrics(), {'source_frames_decoded': 3, 'frames_replaced': 2})
        last = reader.frames.get_nowait()
        self.assertEqual(last.frame_id, 3)
        self.assertEqual(last.source_time['relative_seconds'], .16)
        self.assertNotIn('observation_anchor', last.source_time)

    def test_live_time_is_anchored_once_and_preserves_real_interruptions(self):
        first = datetime(2026, 1, 1, tzinfo=timezone.utc)
        with patch('worker.datetime') as clock:
            clock.now.side_effect = [first, first - timedelta(seconds=1)]
            reader, _ = self.decode([100, 101, 114])
        self.assertTrue(reader.errors.empty())
        self.assertEqual(clock.now.call_count, 1)
        last = reader.frames.get_nowait()
        self.assertEqual(last.timestamp, first + timedelta(milliseconds=560))
        self.assertEqual(last.source_time['relative_seconds'], .56)

    def test_invalid_and_reset_pts_fail_closed(self):
        for times in ([None], [1, 1], [7, 6], [3, None]):
            reader, _ = self.decode(times)
            self.assertIsInstance(reader.errors.get_nowait(), WorkerError)

    def test_no_network_study_speed_or_offline_origin(self):
        base = dict(source=__file__, simulate_live=True, offline=False, weights=Path('unused'),
                    session_id='simulated', max_fps=30, max_frames=5, engine='openvino')
        for override in (dict(source='rtsp://127.0.0.1:8554/alain-camera-01'),
                         dict(source='//server/drive/clip.mp4'), dict(study_enabled=True),
                         dict(speed_calibration=Path('unused')), dict(inference_requests=3),
                         dict(offline=True), dict(offline_origin='2020-01-01T00:00:00Z'),
                         dict(simulate_uvh_delay_ms=20), dict(live_uvh_hz=25)):
            with self.subTest(override=override), self.assertRaises(WorkerError):
                run_worker(**(base | override))
