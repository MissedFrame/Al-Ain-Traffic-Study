"""Cold/warm recorded replay, native timing, artifact proof, and metric bounds."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from traffic_api.recording_measurements import (
    RecordingEvidenceError, measure_recording, validate_measurement_config,
)
from traffic_api.recording_report import ObservedRecordingFacts


ORIGIN = datetime(2000, 1, 1, tzinfo=timezone.utc)
SESSION = '00000000-0000-4000-8000-000000000011'
TRACK = '00000000-0000-4000-8000-000000000012'
CAMERA = '00000000-0000-4000-8000-000000000013'
RUN = '00000000-0000-4000-8000-000000000014'
LINE = {'name': 'Main', 'start': [.2, .5], 'end': [.8, .5],
        'positive_label': 'Inbound', 'negative_label': 'Outbound'}
CUDA_PROFILE = {'runtime_backend': 'onnxruntime', 'requested_device': 'cuda',
                'execution_provider': 'CUDAExecutionProvider', 'device': 'cuda:0', 'use_tf32': 0,
                'runtime_manifest_sha256': 'c' * 64}


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _json(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True).encode('ascii')


def _stamp(us):
    return (ORIGIN + timedelta(microseconds=us)).isoformat()


class Fixture:
    def __init__(self, root, bottoms, *, times=None, state='completed', review_origin='operator_entry', cuda=False):
        self.directory = root / 'run'
        self.directory.mkdir()
        self.cache = root / 'cache'
        self.times = times or [index*100_000 for index in range(len(bottoms))]
        self.frames = len(bottoms)
        self.epoch = SESSION + ':source'
        self.input_sha = _sha(b'retained sample')
        (self.directory/'retained-input.mp4').write_bytes(b'retained sample')
        self.identity = {'run_id': RUN, 'session_id': SESSION, 'camera_id': CAMERA,
                         'input_id': 'import-fixture', 'input_sha256': self.input_sha, 'model_id': TRACK,
                         'model_sha256': 'a'*64, 'config_sha256': 'b'*64, 'origin': _stamp(0), 'origin_kind': 'test'}
        if cuda:
            self.identity['recording_execution_profile'] = CUDA_PROFILE.copy()
        manifest_sha = self.save('manifest.json', self.identity)
        retained = {'input_sha256': self.input_sha, 'bytes': len(b'retained sample'),
                    'retained_file': 'retained-input.mp4', 'run_id': RUN, 'input_id': 'import-fixture'}
        retained_sha = self.save('retention-manifest.json', retained)
        self.status = {**self.identity, 'run_manifest_sha256': manifest_sha, 'source_epoch': self.epoch,
                       'state': state, 'drain_state': 'drained', 'error_code': None, 'journal_pending': 0,
                       'accepted_frames': self.frames, 'rejected_frames': 0, 'processed_frames': self.frames,
                       'persisted_tracks': 1, 'observed_start': _stamp(0), 'observed_end': _stamp(self.times[-1]),
                       'first_pts': 15, 'time_base_num': 1, 'time_base_den': 1_000_000,
                       'retention': {'manifest_sha256': retained_sha, 'bytes': retained['bytes'], 'sha256': self.input_sha}}
        self.run = {**self.status, 'final_status_sha256': self.save('status.json', self.status),
                    'durable_session_closed': True, 'durable_last_frame_id': self.frames}
        self.ready = {'type': 'ready', 'session_id': SESSION, 'device': 'cpu', 'requested_device': 'cpu',
                      'time_provenance': {'mode': 'source_pts'}}
        if cuda:
            self.ready.update(CUDA_PROFILE, fallback_reason=None)
        self.save('worker-ready.json', self.ready)
        self.save('close-receipt.json', {'completed': True, 'worker_alive': False, 'ingress_pending': 0, 'error': None,
                                        'session_close': {'session_id': SESSION}})
        self.save('drain-receipt.json', {'state': 'drained', 'last_observed_backlog': 0})
        self.rows = [self.ready]
        anchor = {'schema_version': 1, 'epoch': self.epoch, 'anchor_pts': 15, 'anchor_utc': _stamp(0),
                  'time_base_num': 1, 'time_base_den': 1_000_000, 'origin_kind': 'test',
                  'mapping_method': 'declared_offline_first_pts'}
        for frame_id, (us, y) in enumerate(zip(self.times, bottoms), start=1):
            obj = {'track_id': SESSION + ':1', 'label': 'car', 'box': [.45, y-.05, .55, y],
                   'confirmed': frame_id >= 2, 'observed': True, 'first_frame_id': 1,
                   'track_hits': frame_id, 'first_seen_at': _stamp(0)}
            ahead = frame_id+2 if state == 'stopped' else min(frame_id+2, self.frames)
            self.rows.append({'type': 'frame', 'session_id': SESSION, 'frame_id': frame_id,
                              'width': 1920, 'height': 1080, 'timestamp': _stamp(us), 'objects': [obj],
                              'tracking': {'algorithm': 'motion_v2', 'min_hits': 2, 'max_lost_seconds': 1.5, 'ended_ids': []},
                              'source_frames_decoded': ahead, 'frames_replaced': 0,
                              'source_time': {'epoch': self.epoch, 'pts': us+15, 'time_base_num': 1,
                                              'time_base_den': 1_000_000, 'time_base': '1/1000000',
                                              'relative_seconds': us/1_000_000, 'observation_anchor': anchor}})
        self.tracks = [{'track_id': TRACK, 'source_track_id': 1, 'first_frame_id': 1, 'first_seen_us': 0,
                        'last_frame_id': self.frames, 'last_seen_us': self.times[-1],
                        'observation_count': self.frames, 'observed_label': 'car', 'study_class': 'LV',
                        'review_status': 'assigned', 'review_origin': review_origin}]
        self.write_log()

    def save(self, name, data):
        raw = _json(data)
        (self.directory/name).write_bytes(raw)
        return _sha(raw)

    def write_log(self):
        (self.directory/'worker.ndjson').write_bytes(b''.join(_json(row)+b'\r\n' for row in self.rows))

    def measure(self, config=None, *, start=0, end=None, cancelled=None):
        return measure_recording(self.directory, self.cache, self.run, self.tracks,
                                 {'lines': [LINE]} if config is None else config,
                                 start_us=start, end_us=self.times[-1]+1 if end is None else end, cancelled=cancelled)


class RecordingMeasurementTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_stable_crossings_directions_and_warm_projection_match(self):
        recording = Fixture(self.root, [.3, .3, .7, .7, .3, .3])
        first = recording.measure()
        with patch('traffic_api.recording_measurements._write_projection', side_effect=AssertionError('cache miss')):
            self.assertEqual(first, recording.measure())
        self.assertEqual([(row['direction'], row['elapsed_us'], row['study_class']) for row in first['events']],
                         [('Inbound', 150_000, 'LV'), ('Outbound', 350_000, 'LV')])
        self.assertEqual(first['coverage'], [{'start_us': 0, 'end_us': 500_001, 'observed_us': 500_001, 'status': 'partial'}])
        summary = recording.measure(start=150_000, end=350_000)
        self.assertEqual([row['direction'] for row in summary['events']], ['Inbound'])
        self.assertFalse(first['source']['field_accepted'])
        self.assertEqual(first['source']['frames'], 6)

    def test_stop_prefix_accepts_decoder_prefetch_beyond_last_accepted_frame(self):
        recording = Fixture(self.root, [.3, .3, .7, .7], state='stopped')
        self.assertEqual(len(recording.measure()['events']), 1)

    def test_cuda_receipt_allows_observed_results_and_measurement_replay(self):
        recording = Fixture(self.root, [.3, .3, .7, .7], cuda=True)
        selection = ObservedRecordingFacts().select(recording.directory, recording.cache, recording.run,
            recording.tracks, {'start_us': 0, 'end_us': 300_001})
        self.assertEqual((selection['observed_frames'], selection['total_tracks'], selection['first_hits']),
                         (4, 1, {1: 100_000}))
        result = recording.measure()
        self.assertEqual([row['direction'] for row in result['events']], ['Inbound'])
        self.assertEqual(result['source']['worker_ready_sha256'], _sha(_json(recording.ready)))

    def test_cuda_ready_requires_exact_runtime_and_explicit_no_fallback(self):
        recording = Fixture(self.root, [.3, .3, .7, .7], cuda=True)
        ready = recording.ready.copy()
        for changes in ({'runtime_backend': 'openvino'}, {'requested_device': 'cpu'},
                        {'execution_provider': 'CPUExecutionProvider'}, {'device': 'cuda:1'},
                        {'use_tf32': False}, {'use_tf32': 0.0}, {'use_tf32': 1},
                        {'runtime_manifest_sha256': 'e' * 64}, {'fallback_reason': 'cpu_fallback'}):
            with self.subTest(changes=changes):
                recording.save('worker-ready.json', {**ready, **changes})
                with self.assertRaisesRegex(RecordingEvidenceError, 'CUDA worker receipt'):
                    recording.measure()
        ready.pop('fallback_reason')
        recording.save('worker-ready.json', ready)
        with self.assertRaisesRegex(RecordingEvidenceError, 'CUDA worker receipt'):
            recording.measure()

    def test_cuda_execution_profile_is_required_across_all_sealed_receipts(self):
        recording = Fixture(self.root, [.3, .3, .7, .7], cuda=True)
        field = 'recording_execution_profile'
        run = recording.run.copy()
        for profile in (None, {**CUDA_PROFILE, 'device': 'cuda:1'}, {**CUDA_PROFILE, 'use_tf32': False}):
            with self.subTest(profile=profile):
                recording.run = {**run, field: profile}
                with self.assertRaisesRegex(RecordingEvidenceError, 'CUDA execution profile'):
                    recording.measure()
        recording.run = run
        changed = {**CUDA_PROFILE, 'runtime_manifest_sha256': 'C' * 64}
        manifest_sha = recording.save('manifest.json', {**recording.identity, field: changed})
        status = {**recording.status, field: changed, 'run_manifest_sha256': manifest_sha}
        status_sha = recording.save('status.json', status)
        recording.run = {**run, **status, 'final_status_sha256': status_sha}
        recording.save('worker-ready.json', {**recording.ready, **changed})
        with self.assertRaisesRegex(RecordingEvidenceError, 'CUDA execution profile'):
            recording.measure()

    def test_cuda_raw_header_cannot_substitute_boolean_for_integer_tf32(self):
        recording = Fixture(self.root, [.3, .3, .7, .7], cuda=True)
        recording.rows[0] = {**recording.ready, 'use_tf32': False}
        recording.write_log()
        with self.assertRaisesRegex(RecordingEvidenceError, 'worker log does not match'):
            recording.measure()

    def test_cuda_ready_cannot_open_a_legacy_cpu_recording(self):
        recording = Fixture(self.root, [.3, .3, .7, .7])
        recording.save('worker-ready.json', {**recording.ready, **CUDA_PROFILE, 'fallback_reason': None})
        with self.assertRaisesRegex(RecordingEvidenceError, 'CPU worker receipt'):
            recording.measure()

    def test_gap_does_not_bridge_count_and_incomplete_zero_is_unknown(self):
        recording = Fixture(self.root, [.3, .3, .7, .7], times=[0, 100_000, 900_001, 1_000_000])
        measure = recording.measure()
        self.assertEqual(measure['events'], [])
        self.assertEqual(measure['coverage'][0]['status'], 'incomplete')
        self.assertTrue(all(row['count'] is None for row in measure['summaries']['passages']))

    def test_turns_and_speed_share_native_elapsed_times(self):
        recording = Fixture(self.root, [.1, .1, .3, .3, .5, .7, .9, .9], review_origin='automated')
        config = {'turns': {'approaches': [
            {'key': 'north', 'label': 'North', 'start': [.3, .2], 'end': [.7, .2],
             'enter_direction': 'negative_to_positive'},
            {'key': 'south', 'label': 'South', 'start': [.3, .8], 'end': [.7, .8],
             'enter_direction': 'positive_to_negative'}],
            'routes': [{'from_approach': 'north', 'to_approach': 'south', 'turn': 'through'}]},
            'speeds': [{'name': 'Section', 'gate_a': {'start': [.3, .2], 'end': [.7, .2]},
                        'gate_b': {'start': [.3, .8], 'end': [.7, .8]},
                        'distance_m': 10, 'reference': 'synthetic test reference'}]}
        result = recording.measure(config)
        turn, speed = result['events']
        self.assertEqual((turn['kind'], turn['elapsed_us'], turn['exit_elapsed_us'], turn['direction']),
                         ('turn', 150_000, 550_000, 'through'))
        self.assertIsNone(turn['study_class'])
        self.assertEqual((speed['kind'], speed['elapsed_us'], speed['gate_a_us'], speed['gate_b_us']),
                         ('speed', 550_000, 150_000, 550_000))
        self.assertAlmostEqual(speed['speed_kmh'], 90.)
        a_to_b = result['summaries']['speeds'][0]
        self.assertEqual((a_to_b['n'], a_to_b['status']), (1, 'exploratory'))
        self.assertAlmostEqual(a_to_b['p85_kmh'], 90.)
        self.assertEqual(result['summaries']['speeds'][1]['n'], 0)

    def test_malformed_stream_or_durable_track_projection_rejected(self):
        recording = Fixture(self.root, [.3, .3, .7, .7])
        recording.rows[2]['frame_id'] = 3
        recording.write_log()
        with self.assertRaisesRegex(RecordingEvidenceError, 'incomplete or out of order'):
            recording.measure()
        recording.rows[2]['frame_id'] = 2
        recording.write_log()
        recording.tracks[0]['observation_count'] = 3
        with self.assertRaisesRegex(RecordingEvidenceError, 'durable source track'):
            recording.measure()
        self.assertEqual(list(recording.cache.glob('*.json')), [])

    def test_mutated_cached_trajectory_cannot_publish(self):
        recording = Fixture(self.root, [.3, .3, .7, .7])
        recording.measure()
        compact = next(recording.cache.glob('*.ndjson'))
        with compact.open('ab') as output:
            output.write(b'[16,1000,[],[]]\n')
        with self.assertRaisesRegex(RecordingEvidenceError, 'different size'):
            recording.measure()

    def test_same_size_cache_edit_cannot_publish(self):
        recording = Fixture(self.root, [.3, .3, .7, .7])
        recording.measure()
        compact = next(recording.cache.glob('*.ndjson'))
        data = compact.read_bytes()
        changed = data.replace(b'0.45', b'0.46', 1)
        self.assertNotEqual(data, changed)
        compact.write_bytes(changed)
        with self.assertRaisesRegex(RecordingEvidenceError, 'sealed projection'):
            recording.measure()

    def test_cancellation_before_evidence_io_is_interrupt(self):
        recording = Fixture(self.root, [.3, .3, .7, .7])
        token = Event()
        token.set()
        with self.assertRaises(InterruptedError):
            recording.measure(cancelled=token)
        self.assertFalse(recording.cache.exists())

    def test_speed_requires_measured_distance_reference_and_disjoint_gates(self):
        gate = {'start': [.3, .2], 'end': [.7, .2]}
        with self.assertRaisesRegex(ValueError, 'distinct and disjoint'):
            validate_measurement_config({'speeds': [{'name': 'Section', 'gate_a': gate, 'gate_b': gate,
                'distance_m': 10, 'reference': 'synthetic test reference'}]})


if __name__ == '__main__':
    unittest.main()
