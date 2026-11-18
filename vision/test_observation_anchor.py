"""Public clock and actual worker-wire checks using fake decoder/detector boundaries."""
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import unittest

import numpy as np
from source_time import PresentationClock
from worker import LatestFrameReader, run_worker
from motion_tracker import MotionTracker
from test_worker import FakeDetector


class ObservationAnchorTests(unittest.TestCase):
    def test_public_anchor_uses_first_native_pts_even_when_only_later_frame_is_retained(self):
        clock = PresentationClock('2026-11-14T12:00:00+04:00')
        with self.assertRaises(ValueError):
            clock.observation_anchor('epoch')
        clock.observe(900000, Fraction(1, 90000))
        retained = clock.observe(945000, Fraction(1, 90000))
        mapping = clock.observation_anchor('epoch')
        self.assertEqual(mapping, {'schema_version': 1, 'epoch': 'epoch', 'anchor_pts': 900000,
            'time_base_num': 1, 'time_base_den': 90000, 'anchor_utc': '2026-11-14T08:00:00.000000Z',
            'origin_kind': 'test', 'mapping_method': 'declared_offline_first_pts'})
        self.assertEqual(retained.timestamp, datetime(2026, 11, 14, 8, 0, 0, 500000, tzinfo=timezone.utc))
        mapping['anchor_pts'] = 0
        self.assertEqual(clock.observation_anchor('epoch')['anchor_pts'], 900000)

    def test_negative_pts_and_changed_epoch_base_or_origin_kind_are_not_silently_reanchored(self):
        clock = PresentationClock('2026-11-14T08:00:00Z')
        clock.observe(-500, Fraction(1, 1000))
        first = clock.observation_anchor('epoch', 'recorded')
        clock.observe(-400, Fraction(1, 1000))
        self.assertEqual(clock.observation_anchor('epoch', 'recorded'), first)
        for epoch, kind in [('other', 'recorded'), ('epoch', 'test'), ('epoch', 'decode')]:
            with self.subTest(epoch=epoch, kind=kind), self.assertRaises(ValueError):
                clock.observation_anchor(epoch, kind)
        with self.assertRaisesRegex(ValueError, 'observation time base changed'):
            clock.observe(-3000, Fraction(1, 10000))
        self.assertEqual(clock.observation_anchor('epoch', 'recorded'), first)

    def test_prepublication_base_change_preserves_legacy_time_but_permanently_fences_anchor(self):
        clock = PresentationClock('2026-11-14T08:00:00Z')
        clock.observe(100, Fraction(1, 100))
        changed = clock.observe(1100, Fraction(1, 1000))
        self.assertEqual(changed.relative_seconds, .1)
        self.assertEqual(changed.timestamp, datetime(2026, 11, 14, 8, 0, 0, 100000, tzinfo=timezone.utc))
        with self.assertRaisesRegex(ValueError, 'anchor unavailable.*time base change'):
            clock.observation_anchor('epoch')
        # Returning to the original base cannot reset first PTS/origin or restore eligibility.
        later = clock.observe(120, Fraction(1, 100))
        self.assertEqual(later.relative_seconds, .2)
        with self.assertRaisesRegex(ValueError, 'anchor unavailable.*time base change'):
            clock.observation_anchor('other-epoch', 'recorded')
        # A rejected sample is different: no presentation state or anchor eligibility changes.
        unchanged = PresentationClock('2026-11-14T08:00:00Z')
        unchanged.observe(100, Fraction(1, 100))
        with self.assertRaisesRegex(ValueError, 'strictly increasing'):
            unchanged.observe(90, Fraction(1, 1000))
        mapping = unchanged.observation_anchor('epoch')
        self.assertEqual((mapping['anchor_pts'], mapping['time_base_num'], mapping['time_base_den']), (100, 1, 100))
        self.assertEqual(mapping['anchor_utc'], '2026-11-14T08:00:00.000000Z')

    @staticmethod
    def fake_av():
        class Container:
            streams = SimpleNamespace(video=[SimpleNamespace(thread_type=None)])
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def decode(self, _):
                for pts in (900000, 945000, 990000):
                    yield SimpleNamespace(pts=pts, time_base=Fraction(1, 90000),
                        to_ndarray=lambda **_: np.zeros((40, 40, 3), np.uint8))
        return SimpleNamespace(open=lambda *_, **__: Container())

    def test_actual_offline_reader_worker_wire_repeats_original_anchor_without_helper_enrichment(self):
        av = self.fake_av()
        def reader(source, **kwargs):
            kwargs['av_module'] = av
            return LatestFrameReader(source, **kwargs)
        with TemporaryDirectory() as temporary:
            source = Path(temporary) / 'fake-decoder-input.mp4'
            source.touch()
            output = []
            with patch('worker.LatestFrameReader', reader):
                status = run_worker(str(source), offline=True, offline_origin='2026-11-14T08:00:00Z',
                    offline_origin_kind='test', weights=Path('injected-no-model'),
                    session_id='22222222-2222-4222-8222-222222222222', max_frames=3,
                    max_fps=10000, detector=FakeDetector([]), trackers=MotionTracker(), emit=output.append)
            self.assertEqual(status, 0)
            frames = [item for item in output if item['type'] == 'frame']
            self.assertEqual([item['source_time']['pts'] for item in frames], [900000, 945000, 990000])
            mappings = [item['source_time']['observation_anchor'] for item in frames]
            self.assertEqual(len(mappings), 3)
            self.assertTrue(all(mapping == mappings[0] for mapping in mappings))
            self.assertEqual(mappings[0]['anchor_pts'], 900000)
            self.assertEqual(mappings[0]['anchor_utc'], '2026-11-14T08:00:00.000000Z')
            self.assertTrue(all(item['source_time']['epoch'] == mappings[0]['epoch'] for item in frames))

    def test_live_decode_clock_has_no_declared_observation_anchor(self):
        reader = LatestFrameReader('fake-live-decoder', offline=False, av_module=self.fake_av())
        reader.start()
        try:
            frame = reader.frames.get(timeout=2)
            self.assertNotIn('observation_anchor', frame.source_time)
        finally:
            reader.close()
        self.assertFalse(reader.thread.is_alive())


if __name__ == '__main__':
    unittest.main()
