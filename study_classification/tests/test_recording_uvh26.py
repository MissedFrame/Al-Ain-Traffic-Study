from datetime import timedelta
from fractions import Fraction
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

from PIL import Image

from study_classification import recording_uvh26 as uvh26


class RecordingUVH26Tests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.run_id = str(UUID(int=17))
        self.directory = self.root / self.run_id
        self.trajectory = self.directory / 'trajectory-cache' / ('f' * 64 + '.ndjson')
        self.trajectory.parent.mkdir(parents=True)
        self.receipt = self.directory / uvh26.UVH26_RECEIPT_NAME
        self.clocks = [0, 3864, 7680, 11520, 15360, 19200, 23040, 26880, 30720, 32640, 34560]
        self.boxes = [(i / 10, .2, i / 10 + .08, .6) for i in range(1, 8)]
        labels = ['car', 'car', 'motorcycle', 'car', 'truck', 'motorcycle', 'person', 'truck', 'car']
        self.boxes.extend([self.boxes[-1], (.9, .2, .9, .6)])
        self.end = 2_250_000
        self.index_digest = 'b' * 64
        first_hit = 251_562
        self.tracks = {key: {'observed_label': label, 'track_id': str(UUID(int=key)),
                             'first_seen_us': 0, 'last_seen_us': 2_125_000, 'first_frame_id': 1,
                             'last_frame_id': 10, 'observation_count': 9}
                       for key, label in enumerate(labels, 1)}
        self.scope = {'start_us': 0, 'end_us': self.end + 1, 'observed_end_us': self.end,
                      'whole': True, 'partial': False}
        rows = [[track['track_id'], key, track['observed_label'], 0, 2_125_000, 1, 10, 9, False, first_hit]
                for key, track in self.tracks.items()]
        evidence = {'mode': 'observed_v1', 'scope': self.scope, 'index_receipt_sha256': self.index_digest,
                    'observed_frames': len(self.clocks), 'tracks': rows,
                    'intervals': [{'start_us': 0, 'end_us': self.end + 1, 'track_starts': 9,
                                   'motor_vehicle_track_starts': 8}]}
        self.observed_digest = hashlib.sha256(uvh26.crops._canonical(evidence)).hexdigest()
        objects = [[key, label, box, True, True] for key, (label, box) in enumerate(zip(labels, self.boxes), 1)]
        frames = [[pts, timedelta(seconds=float(Fraction(pts, 15360))).microseconds + pts // 15360 * 1_000_000,
                   [], objects if pts in self.clocks[1:-1] else []]
                  for pts in self.clocks]
        data = b''.join(uvh26.crops._canonical(frame) + b'\n' for frame in frames)
        self.trajectory.write_bytes(data)
        self.source = {'trajectory_bytes': len(data), 'trajectory_sha256': hashlib.sha256(data).hexdigest(),
                       'raw_log_sha256': 'd' * 64, 'source_width': 640, 'source_height': 360, 'first_pts': 0,
                       'last_pts': self.clocks[-1], 'time_base_num': 1, 'time_base_den': 15360,
                       'frames': len(self.clocks)}
        self.run = {'run_id': self.run_id, 'session_id': str(UUID(int=18)), 'input_sha256': 'e' * 64,
                    'recording_pilot_policy': 'uvh26', 'worker_trace_sha256': self.source['raw_log_sha256']}
        self.fingerprint = {'run_receipts': {'run_manifest_sha256': 'a' * 64, 'final_status_sha256': 'c' * 64}}
        self.facts = {'classification_evidence': {'projection_id': self.trajectory.stem,
                       'trajectory_sha256': self.source['trajectory_sha256'],
                       'raw_log_sha256': self.source['raw_log_sha256']}}
        self.enterContext(patch.object(uvh26.pilot, '_observed_inputs', return_value=(self.run, self.source,
                         self.fingerprint, self.tracks, self.tracks, self.scope, self.observed_digest)))
        self.enterContext(patch.object(uvh26.pilot, '_index_binding', return_value=self.index_digest))
        self.enterContext(patch.object(uvh26.crops, '_visit_native_crops', self._visit_native))
        # The stub visitor has no decoder dependency. Verify model setup still imports PyAV first.
        self.import_runtime = self.enterContext(patch.object(uvh26, 'import_module', return_value=None))
        self.detector = Mock(provenance={'model': f'{uvh26.MODEL_ID}/{uvh26.CHECKPOINT}',
                                        'device': 'cuda', 'model_revision': uvh26.MODEL_REVISION,
                                        'checkpoint_sha256': uvh26.UVH26_MODEL['checkpoint_sha256'],
                                        'rtdetr_revision': uvh26.UPSTREAM_REVISION,
                                        'annotation_revision': uvh26.ANNOTATION_REVISION})
        self.detector.predict.side_effect = self._predict
        self.factory = Mock(return_value=self.detector)
        self.batch_sizes = []

    def _visit_native(self, media, wanted, clocks, run, source, fingerprint, visit, *, cancelled=None):
        self.assertEqual(media, self.directory / 'retained-input.mp4')
        self.assertEqual(clocks, self.clocks)
        self.assertEqual(list(wanted), self.clocks[1:-1])
        for pts in clocks:
            uvh26.crops._check_cancelled(cancelled)
            for item in wanted.pop(pts, ()):
                with Image.new('RGB', (640, 360)) as image:
                    visit(item, image)

    def _predict(self, images):
        self.batch_sizes.append(len(images))
        self.assertTrue(all(image.shape == (360, 640, 3) and image.dtype.name == 'uint8' for image in images))
        labels = ['Sedan', 'Two-wheeler', 'Van', 'Bus', 'Van', 'Two-wheeler', 'Bus']
        return [[(label, .9, box) for label, box in zip(labels, self.boxes[:7], strict=True)] for _ in images]

    def _run(self, **kwargs):
        return uvh26.run_observed_uvh26(self.directory, self.trajectory, self.facts, self.root,
                                       detector_factory=self.factory, **kwargs)

    def test_v3_receipt_preserves_track_ids_and_abstains_for_disagreements(self):
        result = self._run()
        self.assertEqual(json.loads(self.receipt.read_bytes()), result)
        payload = result['payload']
        self.assertEqual(payload['schema_version'], 3)
        self.assertEqual(payload['evidence'], self.facts['classification_evidence'])
        self.assertEqual(payload['model'], uvh26.UVH26_MODEL | {'device': 'cuda'})
        self.assertEqual(payload['policy'], uvh26.uvh26_policy())
        self.assertEqual(result['payload_sha256'], hashlib.sha256(uvh26.crops._canonical(payload)).hexdigest())
        rows = {row['source_track_id']: (row['study_class'], row['reason']) for row in payload['rows']}
        self.assertEqual(rows, {1: ('LV', 'consistent_track_votes'), 2: ('UNKNOWN', 'motorcycle_family_conflict'),
                                3: ('UNKNOWN', 'motorcycle_family_conflict'), 4: ('UNKNOWN', 'car_to_heavy_vehicle'),
                                5: ('MV', 'consistent_track_votes'), 6: ('MC', 'consistent_track_votes'),
                                8: ('UNKNOWN', 'no_matched_views'), 9: ('UNKNOWN', 'no_matched_views')})
        for row in payload['rows']:
            self.assertEqual(row['track_id'], self.tracks[row['source_track_id']]['track_id'])
        self.import_runtime.assert_called_once_with('av')
        self.factory.assert_called_once_with(self.root, 'cuda')
        self.assertEqual(self.batch_sizes, [8, 1])
        with self.assertRaises(FileExistsError):
            self._run()
        self.assertEqual(json.loads(self.receipt.read_bytes()), result)

    def test_policy_and_trace_are_checked_before_model_load(self):
        self.run['recording_pilot_policy'] = 'adaptive'
        with self.assertRaisesRegex(ValueError, 'differs from the sealed recording'):
            self._run()
        self.run['recording_pilot_policy'] = 'uvh26'
        self.run['worker_trace_sha256'] = 'a' * 64
        with self.assertRaisesRegex(ValueError, 'differs from the sealed recording'):
            self._run()
        self.factory.assert_not_called()
        self.assertFalse(self.receipt.exists())

    def test_query_aware_run_publishes_v4_once_with_the_promoted_policy_and_timing(self):
        from study_classification.uvh26_shadow import query_aware_policy

        self.run['recording_pilot_policy'] = uvh26.UVH26_QUERY_RECORDING_POLICY
        self.detector.predict_query_aware.side_effect = self._predict
        receipt = self._run()
        payload = receipt['payload']
        path = self.directory / uvh26.pilot.UVH26_QUERY_RECEIPT_NAME
        self.assertEqual(json.loads(path.read_bytes()), receipt)
        self.assertFalse(self.receipt.exists())
        self.assertEqual(payload['schema_version'], 4)
        self.assertEqual(payload['policy'], query_aware_policy(production=True))
        self.assertEqual(payload['processing']['first_frames'], 9)
        self.assertEqual(payload['processing']['recovery_frames'], 0)
        self.assertGreaterEqual(payload['processing']['first_ms'], 0)
        self.assertEqual(payload['rows'][1]['reason'], 'motorcycle_family_conflict')
        self.detector.predict.assert_not_called()
        self.run['recording_pilot_policy'] = 'uvh26'
        with self.assertRaises(FileExistsError):
            self._run()

    def test_v5_uses_only_decisive_same_query_matches_and_keeps_family_guards(self):
        from study_classification.uvh26_shadow import query_aware_policy

        self.run['recording_pilot_policy'] = uvh26.UVH26_REVISED_RECORDING_POLICY
        a, b, c, d, e = self.boxes[:5]
        hypotheses = [
            (1, ('Sedan', .65, a)), (1, ('Van', .45, a)),  # Exactly at both thresholds.
            (2, ('Van', .65, b)), (2, ('Sedan', .451, b)),  # Insufficient margin.
            (3, ('Two-wheeler', .93, c)), (4, ('Sedan', .45, c)),  # Different queries.
            (5, ('Bus', .90, d)), (5, ('Van', .46, d)),  # Car-to-heavy guard.
            (6, ('Van', .649, e)), (6, ('Sedan', .35, e)),  # Insufficient confidence.
        ]
        self.detector.predict_query_evidence.side_effect = lambda images: [hypotheses for _ in images]
        receipt = self._run()
        payload = receipt['payload']
        path = self.directory / uvh26.pilot.UVH26_REVISED_RECEIPT_NAME
        self.assertEqual(json.loads(path.read_bytes()), receipt)
        self.assertEqual(payload['schema_version'], 5)
        self.assertEqual(payload['policy'], query_aware_policy(production=True, revised=True))
        self.assertEqual(payload['policy']['policy_id'], 'uvh26_revised_matching_v1')
        self.assertEqual(payload['policy']['recovery_policy_id'], 'uvh26_query_aware_v1')
        self.assertEqual(payload['policy']['same_query'], {'min_confidence': .65, 'min_margin': .20})
        self.assertEqual(payload['processing']['first_frames'], 9)
        self.assertEqual(payload['processing']['recovery_frames'], 0)
        self.assertEqual([row['study_class'] for row in payload['rows']], ['LV'] + ['UNKNOWN'] * 7)
        self.assertEqual(payload['rows'][3]['reason'], 'car_to_heavy_vehicle')
        self.detector.predict.assert_not_called()
        self.detector.predict_query_aware.assert_not_called()
        for policy in uvh26.UVH26_RECORDING_POLICIES:
            self.run['recording_pilot_policy'] = policy
            with self.subTest(policy=policy), self.assertRaises(FileExistsError):
                self._run()
        self.assertEqual(json.loads(path.read_bytes()), receipt)

    def test_bad_query_evidence_does_not_publish_or_fall_back_to_v4(self):
        self.run['recording_pilot_policy'] = uvh26.UVH26_REVISED_RECORDING_POLICY
        bad = [(1, ('Sedan', .9, self.boxes[0])), (1, ('Van', .4, self.boxes[1]))]
        self.detector.predict_query_evidence.side_effect = lambda images: [bad for _ in images]
        with self.assertRaisesRegex(uvh26.pilot.PilotModelError, 'scoring did not complete'):
            self._run()
        self.detector.predict_query_aware.assert_not_called()
        self.assertEqual(list(self.directory.glob('automatic-classification-*.json')), [])

    def test_wrong_saved_track_uuid_is_rejected_before_model_load(self):
        self.tracks[1]['track_id'] = str(UUID(int=33))
        with self.assertRaisesRegex(ValueError, 'Reconstructed observed facts differ'):
            self._run()
        self.factory.assert_not_called()
        self.assertFalse(self.receipt.exists())

    def test_incomplete_batch_and_cancellation_publish_nothing(self):
        self.detector.predict.side_effect = None
        self.detector.predict.return_value = []
        with self.assertRaisesRegex(uvh26.pilot.PilotModelError, 'scoring did not complete'):
            self._run()
        self.assertFalse(self.receipt.exists())

        self.detector.predict.reset_mock(side_effect=True, return_value=True)
        self.detector.predict.side_effect = self._predict
        with self.assertRaises(InterruptedError):
            self._run(cancelled=lambda: self.detector.predict.called)
        self.assertFalse(self.receipt.exists())
