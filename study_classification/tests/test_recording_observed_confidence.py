import gzip
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from study_classification import recording_observed_confidence as evidence


class RecordingObservedConfidenceTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name).resolve()
        self.run = {'session_id': 'test-session', 'model_sha256': 'a' * 64, 'recording_pilot_policy': 'adaptive'}
        self.ready = {'type': 'ready', 'session_id': self.run['session_id'],
                      'device': 'cpu', 'requested_device': 'cpu', 'runtime_backend': 'openvino',
                      'execution_provider': 'OpenVINOCPU',
                      'fallback_reason': None, 'recording_analysis_profile': {
                          'tracker_profile': 'confirmed-relative-center', 'input_size': 1280,
                          'model_sha256': self.run['model_sha256'], 'tracker': dict(evidence._ADAPTIVE_TRACKER),
                      }}
        self.source = {'frames': 2, 'first_pts': 100, 'last_pts': 110, 'source_epoch': 'epoch',
                       'source_width': 1920, 'source_height': 1080, 'time_base_num': 1, 'time_base_den': 30000}
        self.rows = [self.frame(1, 100), self.frame(2, 110)]

    def frame(self, frame_id, pts):
        return {'type': 'frame', 'frame_id': frame_id, 'session_id': self.run['session_id'], 'width': 1920,
                'height': 1080, 'source_time': {'pts': pts, 'epoch': 'epoch',
                                                'time_base_num': 1, 'time_base_den': 30000},
                'objects': [{'track_id': 'test-session:12', 'label': 'motorcycle', 'confidence': .68,
                             'confirmed': True, 'observed': True, 'box': [.1, .2, .3, .4]}]}

    def seal(self):
        ready_path = self.directory / 'worker-ready.json'
        raw_path = self.directory / 'worker.ndjson'
        ready_path.write_text(json.dumps(self.ready), encoding='utf-8')
        data = b''.join((json.dumps(row) + '\n').encode() for row in [self.ready, *self.rows])
        raw_path.write_bytes(data)
        self.source['raw_log_sha256'] = hashlib.sha256(data).hexdigest()
        self.run['worker_trace_sha256'] = self.source['raw_log_sha256']
        self.source['worker_ready_sha256'] = hashlib.sha256(ready_path.read_bytes()).hexdigest()
        with raw_path.open('rb') as stream:
            handle = evidence.crops._signature(os.fstat(stream.fileno()))
        self.fingerprint = {'worker_identity': evidence.crops._owned(raw_path), 'worker_handle_identity': handle,
                            'run_receipts': {'worker_ready_sha256': self.source['worker_ready_sha256']}}

    def read(self, **kwargs):
        return list(evidence.iter_observed_detector_frames(self.directory, self.run, self.source,
                                                           self.fingerprint, **kwargs))

    def test_reads_confidence_and_exact_native_pts(self):
        self.seal()
        first, second = self.read()
        self.assertEqual((first[0], second[0]), (100, 110))
        self.assertEqual(first[1][12]['confidence'], .68)
        self.assertEqual(first[1][12]['label'], 'motorcycle')

    def test_gzip_keeps_original_observations_and_rejects_dual_sources(self):
        self.seal()
        original = self.read()
        raw = self.directory / 'worker.ndjson'
        zipped = self.directory / 'worker.ndjson.gz'
        zipped.write_bytes(gzip.compress(raw.read_bytes()))
        with self.assertRaisesRegex(ValueError, 'Ambiguous'):
            self.read()
        raw.rename(self.directory / 'legacy-copy')
        self.fingerprint['worker_identity'] = evidence.crops._owned(zipped)
        with zipped.open('rb') as stream:
            self.fingerprint['worker_handle_identity'] = evidence.crops._signature(os.fstat(stream.fileno()))
        self.assertEqual(self.read(), original)

    def test_rejects_bytes_different_from_the_sealed_raw_digest(self):
        self.seal()
        self.source['raw_log_sha256'] = '0' * 64
        with self.assertRaisesRegex(ValueError, 'adaptive terminal run'):
            self.read()
        self.run['worker_trace_sha256'] = self.source['raw_log_sha256']
        with self.assertRaisesRegex(ValueError, 'sealed worker trace'):
            self.read()

    def test_rejects_repeated_native_pts_even_for_valid_file_hash(self):
        self.rows[1]['source_time']['pts'] = 100
        self.seal()
        with self.assertRaisesRegex(ValueError, 'native recording clock'):
            self.read()

    def test_rejects_cross_label_evidence_for_same_class_repair(self):
        self.rows[1]['objects'][0]['detector_label'] = 'car'
        self.seal()
        with self.assertRaisesRegex(ValueError, 'Invalid observed detector evidence'):
            self.read()

    def test_rejects_predecessor_profile(self):
        self.ready['recording_analysis_profile']['input_size'] = 640
        self.seal()
        with self.assertRaisesRegex(ValueError, 'repaired recording detector'):
            self.read()

    def test_admits_only_a_matching_cuda_profile_with_pinned_runtime_and_precision(self):
        execution = {**evidence._CUDA_EXECUTION, 'runtime_manifest_sha256': 'b' * 64}
        self.ready.update(execution)
        self.seal()
        with self.assertRaisesRegex(ValueError, 'repaired recording detector'):
            self.read()
        self.run['recording_execution_profile'] = execution
        self.assertEqual(len(self.read()), 2)
        for key, value in [('use_tf32', False), ('runtime_manifest_sha256', 'd' * 64),
                           ('fallback_reason', 'CUDA failed')]:
            with self.subTest(key=key):
                old = self.ready[key]
                self.ready[key] = value
                self.seal()
                with self.assertRaisesRegex(ValueError, 'repaired recording detector'):
                    self.read()
                self.ready[key] = old

    def test_polling_can_cancel_between_frames(self):
        self.seal()
        with self.assertRaises(InterruptedError):
            self.read(cancelled=lambda: True)
