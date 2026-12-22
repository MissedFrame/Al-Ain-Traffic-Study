from collections import Counter
from contextlib import nullcontext
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

from PIL import Image

from study_classification import visual_pilot_crops as pilot


class VisualPilotCropTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))

    def test_cuda_run_receipts_require_identical_pinned_execution(self):
        from study_classification.recording_observed_confidence import _CUDA_EXECUTION

        root = self.root.resolve()
        profile = {**_CUDA_EXECUTION, 'runtime_manifest_sha256': 'd' * 64}
        source = {'run_id': root.name, 'input_id': 'test-import', 'input_sha256': 'a' * 64}
        manifest = {**source, 'recording_pilot_policy': 'adaptive', 'recording_execution_profile': profile}
        retention = {**source, 'mode': 'retained_input_copy', 'retained_file': 'retained-input.mp4', 'bytes': 10}
        ready = {**profile, 'fallback_reason': None, 'session_id': 'test', 'time_provenance': {'mode': 'source_pts'}}
        status = {**manifest, 'session_id': 'test', 'state': 'completed', 'drain_state': 'drained',
                  'accepted_frames': 2, 'processed_frames': 2, 'journal_pending': 0, 'rejected_frames': 0}

        def write(name, value):
            data = json.dumps(value).encode()
            (root / f'{name}.json').write_bytes(data)
            return hashlib.sha256(data).hexdigest()

        status['run_manifest_sha256'] = write('manifest', manifest)
        status['retention'] = {'manifest_sha256': write('retention-manifest', retention), 'mode': retention['mode'],
                               'sha256': source['input_sha256'], 'bytes': retention['bytes']}
        write('worker-ready', ready)
        write('close-receipt', {'completed': True})
        write('drain-receipt', {'state': 'drained'})
        for policy in ('adaptive', 'uvh26', 'uvh26_query_aware', 'uvh26_revised_matching'):
            with self.subTest(policy=policy):
                manifest['recording_pilot_policy'] = status['recording_pilot_policy'] = policy
                status['run_manifest_sha256'] = write('manifest', manifest)
                write('status', status)
                self.assertEqual(pilot._sealed_run(root)[0]['recording_execution_profile'], profile)
        manifest['recording_execution_profile'] = {**profile, 'runtime_manifest_sha256': 'e' * 64}
        status['run_manifest_sha256'] = write('manifest', manifest)
        write('status', status)
        with self.assertRaisesRegex(ValueError, 'matching worker'):
            pilot._sealed_run(root)

    def test_compact_trajectory_hash_and_native_timestamp_are_required(self):
        trace = self.root / 'compact.ndjson'
        parts = [[0, 0, [], [[1, 'car', [.2, .2, .4, .4], True, True]]],
                 [17, 17_000, [], [[1, 'car', [.2, .2, .4, .4], True, False]]]]
        track = {'observed_label': 'car', 'first_seen_us': 0, 'last_seen_us': 1_000_000}
        data = b''.join(pilot._canonical(row) + b'\n' for row in parts)
        trace.write_bytes(data)
        source = {'trajectory_bytes': len(data), 'trajectory_sha256': hashlib.sha256(data).hexdigest(),
                  'source_width': 100, 'source_height': 100, 'time_base_num': 1, 'time_base_den': 1000,
                  'first_pts': 0, 'last_pts': 17, 'frames': 2}
        clocks, observations = pilot._candidate_views(trace, source, {1: track})
        self.assertEqual(clocks, [0, 17])
        self.assertEqual([view.pts for view in observations[1]], [0])
        trace.write_bytes(data.replace(b'17000', b'17001'))
        with self.assertRaisesRegex(ValueError, 'verified digest'):
            pilot._candidate_views(trace, source, {1: track})
        source['trajectory_sha256'] = hashlib.sha256(trace.read_bytes()).hexdigest()
        with self.assertRaisesRegex(ValueError, 'native presentation'):
            pilot._candidate_views(trace, source, {1: track})

    def test_sampling_is_repeatable_and_keeps_small_crops_and_input_strata(self):
        tracks = {source: {'track_id': str(UUID(int=source)), 'observed_label': label}
                  for source, label in enumerate(('car',) * 4 + ('truck',) * 4 + ('bus',) * 4, start=1)}
        observed = {source: [pilot.View(pts, stamp, (.1, .1, .2, .2), 11 + source, False)
                             for pts, stamp in ((50, 0), (120, 250_000), (400, 600_000))]
                    for source in tracks}
        picked = pilot._sample(tracks, observed, 2)
        reversed_observations = dict(reversed(list(observed.items())))
        self.assertEqual(picked, pilot._sample(tracks, reversed_observations, 2))
        self.assertEqual(Counter(tracks[source]['observed_label'] for source, _, _ in picked),
                         {'car': 2, 'truck': 2, 'bus': 2})
        self.assertEqual({source for source, _, stratum in picked if stratum == 'difficult'}, {1, 5, 9})
        self.assertEqual({source for source, _, stratum in picked if stratum == 'higher_pixel_detail'}, {4, 8, 12})
        self.assertTrue(all(len(views) == 3 and views[2].elapsed_us - views[1].elapsed_us >= 125_000
                            for _, views, _ in picked))
        self.assertEqual(pilot._three_views(observed[1][:2]), ())

    def test_adaptive_sampling_prefers_interior_and_visible_tracks_before_size(self):
        frames = [
            (0, [[1, 'car', [0., .1, .4, .55], True, True],
                 [2, 'motorcycle', [.5, .5, .9, .9], True, True],
                 [3, 'person', [.5, .5, .66, .9], False, True],
                 [4, 'car', [.85, .2, .85, .4], True, True]]),
            (140, [[1, 'car', [.05, .1, .35, .4], True, True],
                   [2, 'motorcycle', [.6, .6, .9, .9], True, True]]),
            (300, [[1, 'car', [.2, .1, .45, .45], True, True],
                   [3, 'person', [.2, .1, .45, .45], True, False]]),
        ]
        trace, source = self._adaptive_fixture(frames)
        references = {1: {'observed_label': 'car'}, 2: {'observed_label': 'motorcycle'},
                      3: {'observed_label': 'person'}, 4: {'observed_label': 'car'}}
        first_hits = {}
        clocks, views, observations = pilot._adaptive_candidate_views(
            trace, source, references, self._raw_frames(frames), labels={'car', 'motorcycle'}, first_hits=first_hits)
        self.assertEqual(clocks, [0, 140, 300])
        self.assertEqual(first_hits, {1: 0, 2: 0, 4: 0})
        self.assertNotIn(4, views)
        self.assertEqual([view['pts'] for view in views[1]], [140, 300])
        self.assertEqual([view['overlap_fraction'] for view in views[1]], [0, 0])
        self.assertEqual(views[2][0]['pts'], 0)
        self.assertAlmostEqual(views[2][0]['overlap_fraction'], .4)
        self.assertEqual(observations[2], [{'elapsed_us': 0, 'label': 'motorcycle', 'confidence': .82},
                                           {'elapsed_us': 140_000, 'label': 'motorcycle', 'confidence': .61}])

    def test_adaptive_cap_still_verifies_every_frame_and_track(self):
        objects = [[1, 'car', [.2, .2, .45, .45], True, True]]
        frames = [(index * 200, objects) for index in range(105)]
        trace, source = self._adaptive_fixture(frames)
        references = {1: {'observed_label': 'car'}}

        def candidates(detector):
            return pilot._adaptive_candidate_views(trace, source, references, detector,
                                                   labels={'car'}, first_hits={})

        clocks, views, _ = candidates(self._raw_frames(frames))
        self.assertEqual(len(clocks), 105)
        self.assertEqual([view['pts'] for view in views[1]], list(range(0, 96 * 200, 200)))
        raw = list(self._raw_frames(frames))
        raw[-1][1][1]['box'] = [.2, .2, .46, .45]
        with self.assertRaisesRegex(ValueError, 'trajectory track evidence disagree'):
            candidates(iter(raw))
        with self.assertRaisesRegex(ValueError, 'trajectory lengths disagree'):
            candidates(iter(raw[:-1]))

    def test_adaptive_closes_compact_handle_when_raw_proof_raises(self):
        objects = [[1, 'car', [.2, .2, .45, .45], True, True]]
        frames = [(0, objects), (200, objects)]
        trace, source = self._adaptive_fixture(frames)

        def broken_detector():
            yield next(self._raw_frames(frames))
            raise ValueError('worker proof failed after opening both streams')

        try:
            pilot._adaptive_candidate_views(trace, source, {1: {'observed_label': 'car'}},
                                            broken_detector(), labels={'car'}, first_hits={})
        except ValueError as error:
            self.assertIn('worker proof failed', str(error))
            # Retain the traceback while the temporary path is still in use.
            trace.rename(trace.with_name('closed.ndjson'))
        else:
            self.fail('The invalid worker evidence must be rejected')

    def _adaptive_fixture(self, frames):
        data = b''.join(pilot._canonical([pts, pts * 1000, [], rows]) + b'\n' for pts, rows in frames)
        trace = self.root / 'adaptive.ndjson'
        trace.write_bytes(data)
        return trace, {'trajectory_bytes': len(data), 'trajectory_sha256': hashlib.sha256(data).hexdigest(),
                       'source_width': 200, 'source_height': 200, 'time_base_num': 1, 'time_base_den': 1000,
                       'first_pts': frames[0][0], 'last_pts': frames[-1][0], 'frames': len(frames)}

    @staticmethod
    def _raw_frames(frames):
        for pts, rows in frames:
            yield pts, {source_id: {'label': label, 'tracked_label': label, 'confidence': .82 if pts == 0 else .61,
                                    'box': box[:], 'confirmed': confirmed, 'observed': observed}
                        for source_id, label, box, confirmed, observed in rows}

    def test_shared_video_accepts_only_historical_handle_timestamp_drift(self):
        media = self.root / 'runs' / 'first' / 'retained-input.mp4'
        media.parent.mkdir(parents=True)
        data = b'fixture media'
        digest = hashlib.sha256(data).hexdigest()
        master = self.root / 'media' / 'sha256' / (digest + '.mp4')
        master.parent.mkdir(parents=True)
        master.write_bytes(data)
        os.link(master, media)
        with media.open('rb') as stream:
            saved = pilot._signature(os.fstat(stream.fileno()))
        saved[-1] -= 1000
        fingerprint = {'video_identity': pilot._signature(media.lstat()), 'video_handle_identity': saved}
        run = {'retention': {'bytes': len(data)}, 'input_sha256': digest, 'state': 'completed'}
        source = {'time_base_num': 1, 'time_base_den': 1000, 'source_width': 12, 'source_height': 10}
        video = SimpleNamespace(codec_context=SimpleNamespace())
        container = Mock(streams=SimpleNamespace(video=[video]))
        container.decode.return_value = []
        fake_av = SimpleNamespace(open=Mock(return_value=nullcontext(container)))
        with patch.dict(sys.modules, av=fake_av):
            pilot._visit_native_crops(media, {}, [], run, source, fingerprint, None)
            saved[1] += 1
            with self.assertRaisesRegex(ValueError, 'saved SHA-256'):
                pilot._visit_native_crops(media, {}, [], run, source, fingerprint, None)
            self.assertEqual(fake_av.open.call_count, 1)

    def test_exact_pts_and_source_digest_are_checked_before_publishing_pixels(self):
        media = self.root / 'sample.mp4'
        media.write_bytes(b'fixture media')
        buffer = media.open('rb')
        with buffer:
            fingerprint = {'video_identity': pilot._signature(media.lstat()),
                           'video_handle_identity': pilot._signature(os.fstat(buffer.fileno()))}
        run = {'retention': {'bytes': len(media.read_bytes())},
               'input_sha256': hashlib.sha256(media.read_bytes()).hexdigest(), 'state': 'completed'}
        source = {'time_base_num': 1, 'time_base_den': 1000, 'source_width': 12, 'source_height': 10}
        pixel_frame = Mock()
        pixel_frame.pts, pixel_frame.time_base = 52, Fraction(1, 1000)
        pixel_frame.width, pixel_frame.height = 12, 10
        pixel_frame.to_image.return_value = Image.new('RGB', (12, 10), '#123456')
        stage = self.root / 'stage'
        stage.mkdir()
        crop = {'path': 'S01/view-1.png', 'pts': 52, 'bounds_px': (1, 2, 5, 8)}
        rows = [{'crops': [crop]}]
        video = SimpleNamespace(codec_context=SimpleNamespace())
        container = Mock(streams=SimpleNamespace(video=[video]))
        container.decode.side_effect = lambda _: iter([pixel_frame])
        fake_av = SimpleNamespace(open=Mock(return_value=nullcontext(container)))
        with patch.dict(sys.modules, av=fake_av):
            with self.assertRaisesRegex(ValueError, 'exact saved source PTS'):
                pilot._decode_crops(media, stage, rows, [51], run, source, fingerprint)
            self.assertFalse((stage / crop['path']).exists())
            with self.assertRaisesRegex(ValueError, 'saved SHA-256'):
                pilot._decode_crops(media, stage, rows, [52], {**run, 'input_sha256': '0' * 64}, source, fingerprint)
            self.assertEqual(fake_av.open.call_count, 1)
            pilot._decode_crops(media, stage, rows, [52], run, source, fingerprint)
        with Image.open(stage / crop['path']) as saved:
            self.assertEqual(saved.size, (4, 6))
            self.assertEqual(saved.getpixel((0, 0)), (18, 52, 86))
        self.assertEqual(crop['sha256'], hashlib.sha256((stage / crop['path']).read_bytes()).hexdigest())
        self.assertEqual(video.codec_context.thread_count, 4)
        self.assertEqual(fake_av.open.call_args.kwargs, {'mode': 'r', 'format': 'mov', 'options': {
            'enable_drefs': '0', 'use_absolute_path': '0', 'protocol_whitelist': 'file,pipe',
        }})
        self.assertEqual(pilot._bounds((0, 0, .5, .5), 12, 10), (0, 0, 7, 6))
