"""CPU-only tests of the forward-only classifier, its worker handoff and IPC."""

from functools import partial
import io
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

import numpy as np

from backend.src.traffic_api import python_runtime
from study_classification.live_uvh_lock import gpu_reservation
from study_classification.uvh26_matching import classify_track, match_frame
from vision.live_uvh import DelayDetector, LEGACY_POLICY_ID, LiveUVH, MAX_VIEWS, _Cuda, _Frame, _Votes, policy_sha256
from vision.live_uvh_child import MAX_FIELD_BATCH, serve


ROOT = Path(__file__).resolve().parents[1]
SID = '00000000-0000-4000-8000-000000000001'
BOX = (.05, .1, .4, .6)
SEDAN = ('sedan', .93, BOX)
TRUCK = ('truck', .95, BOX)


def frame(n, *, epoch='source', label='car', key=1):
    return _Frame(1, epoch, n+1, n * 100_000, time.perf_counter(), {key: (label, BOX)}, b'', 2, 2)


def metadata(n, *, epoch='source'):
    return {'session_id': SID, 'frame_id': n + 1, 'height': 2, 'width': 2,
            'source_time': {'epoch': epoch, 'relative_seconds': n/10},
            'objects': [{'track_id': SID + ':1', 'label': 'car', 'confirmed': True, 'observed': True,
                         'box': list(BOX)}]}


class VotesTests(unittest.TestCase):
    def test_causal_first_pass_and_explicit_conflict(self):
        votes = _Votes(SID)
        history = []
        for n in range(16):
            predictions = [SEDAN if n < 7 else TRUCK]
            history.append((n * 100_000, match_frame({1: BOX}, predictions)[1]))
            votes.score(frame(n), predictions)
            expected = classify_track(history)
            decision = votes.tracks[1].decision
            if n == 5:
                self.assertEqual(expected['reason'], 'insufficient_support_span')
                self.assertEqual(decision, ('LV', 'consistent_track_votes'))
            else:
                self.assertEqual(decision[0], 'PENDING' if n < 5 else expected['study_class'])
                self.assertEqual(decision[1], expected['reason'])
        self.assertEqual(votes.tracks[1].decision, ('UNKNOWN', 'conflicting_study_classes'))
        self.assertEqual(votes.tracks[1].support, 4)

    def test_extend_endpoint_preserves_independent_votes_and_next_dissent(self):
        votes = _Votes(SID)
        for n in [0, 2, 4]:
            votes.score(frame(n), [SEDAN])
        # A near-duplicate cannot replace a dissenting or unmapped class.
        votes.score(frame(5), [TRUCK])
        self.assertEqual(votes.tracks[1].decision, ('UNKNOWN', 'insufficient_support_span'))
        latest = frame(6)
        latest.elapsed_us = 520_000
        row, = votes.score(latest, [SEDAN])
        self.assertEqual((row['study_class'], row['supporting_views']), ('LV', 3))
        self.assertEqual(len(votes.tracks[1].views), 3)
        revoked, = votes.score(frame(7), [TRUCK])
        self.assertEqual(revoked['study_class'], 'UNKNOWN')
        self.assertEqual(len(votes.tracks[1].views), 4)
        self.assertEqual(votes.tracks[1].views[-1][1].study_class, 'HV')

    def test_distinct_policy_hash_and_legacy_digest(self):
        legacy = policy_sha256(10, 'uvh26_live_query_aware_v1')
        self.assertEqual(legacy, '923df663e54dc6de723071c59192fa95def7c20efc9a518b110cc58cd3d2d7e0')
        self.assertNotEqual(policy_sha256(10), legacy)
        for hz, expected in [(5, 'ddaf027b5a373cba18996bf34c63272ec49a62ef10b51192f355ec3e8e2701f3'),
                             (10, '571835b14d763640a9119f4f9d3f927b95199ebce498af8bc6cbcf0ecc328d0e')]:
            self.assertEqual(policy_sha256(hz, LEGACY_POLICY_ID), expected)
            self.assertNotEqual(policy_sha256(hz), expected)

    def test_review_vetoes_and_foreign_boxes(self):
        for raw, prediction, reason in [('car', TRUCK, 'car_to_heavy_vehicle'),
                                         ('motorcycle', SEDAN, 'motorcycle_family_conflict')]:
            votes = _Votes(SID)
            for n in [0, 2, 5]:
                votes.score(frame(n, label=raw), [prediction])
            self.assertEqual(votes.tracks[1].decision, ('UNKNOWN', reason))
        votes = _Votes(SID)
        for n in [0, 2, 5]:
            sample = frame(n)
            sample.objects[2] = 'person', BOX
            votes.score(sample, [SEDAN])
        self.assertEqual(votes.tracks[1].decision, ('UNKNOWN', 'no_matched_views'))
        self.assertNotIn(2, votes.tracks)

    def test_track_closed_and_epoch_change(self):
        votes = _Votes(SID)
        initial, = votes.score(frame(0), [SEDAN])
        self.assertEqual(initial['track_id'], SID + ':1')
        self.assertEqual(initial['study_class'], 'PENDING')
        votes.score(frame(2), [SEDAN])
        fresh, = votes.score(frame(5, epoch='new'), [SEDAN])
        self.assertEqual(fresh['supporting_views'], 1)
        self.assertGreater(fresh['revision'], initial['revision'])
        final, = votes.expire(5_000_000)
        self.assertEqual((final['study_class'], final['epoch']), ('UNKNOWN', 'new'))
        self.assertFalse(votes.expire())

    def test_stationary_track_evidence_is_bounded(self):
        votes = _Votes(SID)
        for n in range(0, 4*MAX_VIEWS, 2):
            votes.score(frame(n), [SEDAN])
        self.assertEqual(len(votes.tracks[1].views), MAX_VIEWS)
        self.assertEqual(votes.tracks[1].decision[0], 'LV')


class PausedDetector(DelayDetector):
    def __init__(self):
        super().__init__(0)
        self.admitted = threading.Event()
        self.seen = []

    def predict(self, sample):
        self.seen.append(sample)
        self.admitted.set()
        if not self.cancel.wait(3):
            raise TimeoutError
        return [SEDAN]


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.bgr = np.zeros((2, 2, 3), dtype=np.uint8)
        self.sent = []

    def launch(self, detector, hz=10):
        live = LiveUVH(ROOT, SID, self.sent.append, detector=detector, hz=hz)
        self.addCleanup(live.close)
        live.start()
        self.assertTrue(live.ready.wait(2))
        return live

    def test_one_inflight_one_latest_owned_copy(self):
        gpu = PausedDetector()
        live = self.launch(gpu)
        live.submit_frame(self.bgr, metadata(0))
        self.assertTrue(gpu.admitted.wait(2))
        for n in range(1, 21):
            self.bgr.fill(n)
            live.submit_frame(self.bgr, metadata(n))
        self.bgr.fill(255)
        gpu.abort()
        live.close()
        self.assertEqual([x.frame_id for x in gpu.seen], [1, 21])
        self.assertEqual([x.pixels[0] for x in gpu.seen], [0, 20])
        self.assertEqual(live.metrics['dropped'], 19)
        self.assertEqual(live.metrics['scored'], 2)
        self.assertTrue(live.finished.is_set())
        self.assertEqual(self.sent[-1]['state'], 'stopped')
        self.assertEqual([row['study_class'] for packet in self.sent for row in packet['updates']],
                         ['PENDING', 'UNKNOWN'])

    def test_reset_discards_waiting_and_late_results(self):
        gpu = PausedDetector()
        live = self.launch(gpu)
        live.submit_frame(self.bgr, metadata(0))
        self.assertTrue(gpu.admitted.wait(2))
        live.submit_frame(self.bgr, metadata(1))
        live.submit_frame(self.bgr, {**metadata(2), 'source_time': None})
        live.submit_frame(self.bgr, metadata(0, epoch='restart'))
        gpu.abort()
        live.close()
        self.assertEqual(live.metrics['untimed'], 1)
        updates = [row for packet in self.sent for row in packet['updates']]
        self.assertEqual([row['epoch'] for row in updates], ['restart', 'restart'])
        self.assertEqual(live.metrics['dropped'], 2)

    def test_sampling_and_eligibility(self):
        gpu = PausedDetector()
        live = self.launch(gpu, hz=5)
        live.submit_frame(self.bgr, {**metadata(0), 'session_id': 'wrong'})
        for n, key in enumerate(['confirmed', 'observed']):
            meta = metadata(n)
            meta['objects'][0][key] = False
            live.submit_frame(self.bgr, meta)
        live.submit_frame(self.bgr, metadata(2))
        self.assertTrue(gpu.admitted.wait(2))
        live.submit_frame(self.bgr, metadata(3))
        live.submit_frame(self.bgr, metadata(4))
        gpu.abort()
        live.close()
        self.assertEqual([f.frame_id for f in gpu.seen], [3, 5])
        self.assertNotEqual(policy_sha256(10), policy_sha256(5))
        self.assertEqual(self.sent[-1]['model_sha256'], '0'*64)

    def test_stale_input_does_not_queue_gpu_work(self):
        gpu = PausedDetector()
        live = self.launch(gpu)
        live.submit_frame(self.bgr, metadata(0))
        self.assertTrue(gpu.admitted.wait(2))
        live.submit_frame(self.bgr, metadata(1))
        with live._lock:
            live._pending.admitted -= 1
        gpu.abort()
        live.close()
        self.assertEqual(live.metrics['dropped'], 1)
        self.assertEqual([f.frame_id for f in gpu.seen], [1])
        self.assertIn('degraded', {m['state'] for m in self.sent})

    def test_missing_source_clock_does_not_live_forever_as_ready(self):
        live = self.launch(DelayDetector(0))
        live.submit_frame(self.bgr, {**metadata(1), 'source_time': None})
        deadline = time.perf_counter() + 3
        while time.perf_counter() < deadline and self.sent[-1]['state'] != 'degraded':
            time.sleep(.01)
        self.assertEqual(self.sent[-1]['state'], 'degraded')
        self.assertEqual(self.sent[-1]['metrics']['untimed'], 1)
        self.assertEqual(self.sent[-1]['metrics']['scored_hz'], 0.)

    def test_bounded_messages(self):
        live = self.launch(DelayDetector(0))
        meta = metadata(1)
        obj, = meta['objects']
        meta['objects'] = [{**obj, 'track_id': f'{SID}:{n}'} for n in range(1, 201)]
        live.submit_frame(self.bgr, meta)
        live.close()
        self.assertEqual(max(len(packet['updates']) for packet in self.sent), 50)
        self.assertEqual(sum(len(packet['updates']) for packet in self.sent), 400)
        self.assertTrue(all(len(json.dumps(msg)) < 32 * 1024 for msg in self.sent))

    def test_gpu_failures_are_isolated(self):
        for stage, reason in [('start', 'startup_failed'), ('predict', 'inference_failed')]:
            detector = DelayDetector(0)
            with patch.object(detector, stage, side_effect=RuntimeError('sensitive detail')):
                live = LiveUVH(ROOT, SID, self.sent.append, detector=detector)
                live.start()
                if stage == 'predict':
                    self.assertTrue(live.ready.wait(2))
                    live.submit_frame(self.bgr, metadata(0))
                self.assertTrue(live.finished.wait(2))
                live.close()
                self.assertEqual(self.sent[-1]['state'], 'unavailable')
                self.assertEqual(self.sent[-1]['error'], reason)
                self.assertNotIn('sensitive detail', str(self.sent))

    def test_missing_runtime_and_shutdown(self):
        with TemporaryDirectory() as directory:
            live = LiveUVH(directory, SID, self.sent.append)
            live.start()
            self.assertTrue(live.finished.wait(2))
            live.close()
            self.assertEqual(self.sent[-1]['error'], 'runtime_missing')
            self.assertEqual(live.metrics['scored'], 0)


class ProtocolTests(unittest.TestCase):
    def test_fast_predictor_receives_original_bgr_for_mixed_requests(self):
        calls, batches = [], []

        class Model:
            def live_bgr_predictor(self, capacity):
                calls.append(capacity)

                def predict(images):
                    batches.append([im[0, 0].tolist() for im in images])
                    return [[(3, SEDAN)] for _ in images]

                return predict

        reader = io.BytesIO(b'[34,1,1]\n\x01\x02\x03'
                            b'["field_batch",[[35,1,1],[36,1,2]]]\n'
                            b'\x04\x05\x06\x07\x08\x09\x00\x00\x00')
        writer = io.BytesIO()
        serve(reader, writer, Model())
        self.assertEqual(calls, [MAX_FIELD_BATCH])
        self.assertEqual(batches, [[[0, 0, 0]], [[1, 2, 3]], [[4, 5, 6], [7, 8, 9]]])
        ready, single, field = writer.getvalue().splitlines()
        self.assertEqual(ready, b'ready')
        self.assertEqual(json.loads(single)[0], 34)
        self.assertEqual([row[0] for row in json.loads(field)[1]], [35, 36])

    def test_child_rgb_and_sequence(self):
        class FakeModel:
            def predict_query_evidence(self, images):
                self.value = images[0][0, 0].tolist()
                return [[(1, SEDAN), (1, ('van', .4, BOX)), (9, ('van', .1, BOX))]]

        detector = FakeModel()
        writer = io.BytesIO()
        serve(io.BytesIO(b'[34,1,1]\n\x01\x02\x03'), writer, detector)
        self.assertEqual(detector.value, [3, 2, 1])
        header, output = writer.getvalue().splitlines()
        self.assertEqual(header, b'ready')
        self.assertEqual(json.loads(output), [34, [['sedan', .93, list(BOX)]]])
        with self.assertRaises(EOFError):
            serve(io.BytesIO(b'[34,1,1]\n\x01'), writer, detector)
        with self.assertRaises(ValueError):
            serve(io.BytesIO(b'[34,4000,4000]\n'), writer, detector)

    def test_fake_child_uses_real_pipe_and_releases_handles(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / '.toolchain'
            runtime.mkdir()
            (runtime/'studio-uvh26-runtime.json').write_text('{"schema_version":1,"device":"cuda"}')
            code = ("import sys,json; print('ready',flush=True); "
                    "n,h,w=json.loads(sys.stdin.buffer.readline()); "
                    "data=sys.stdin.buffer.read(h*w*3); "
                    "print(json.dumps([n,[len(data)]]),flush=True); sys.stdin.buffer.readline()")
            detector = _Cuda(root)
            with patch('backend.src.traffic_api.python_runtime.python_command',
                       return_value=[sys.executable, '-I', '-S', '-c', code]):
                try:
                    detector.start()
                    sample = frame(3)
                    sample.pixels = bytes(12)
                    self.assertEqual(detector.predict(sample), [12])
                finally:
                    detector.close()
            self.assertIsNotNone(detector.process.poll())

    def test_child_interpreter_follows_the_host_layout(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / '.toolchain'
            runtime.mkdir()
            (runtime/'studio-uvh26-runtime.json').write_text('{"schema_version":1,"device":"cuda"}')
            child = [sys.executable, '-I', '-S', '-c', "import sys; print('ready',flush=True); sys.stdin.buffer.readline()"]
            for windows, layout in ((True, 'Scripts/python.exe'), (False, 'bin/python')):
                detector = _Cuda(root)
                with (self.subTest(windows=windows),
                      patch.object(python_runtime, 'environment_python',
                                   partial(python_runtime.environment_python, windows=windows)),
                      patch.object(python_runtime, 'python_command', return_value=list(child)) as command):
                    try:
                        detector.start()
                    finally:
                        detector.close()
                    self.assertEqual(command.call_args.args[0], runtime / 'uvh26/.venv' / layout)

    def test_gpu_reservation(self):
        with TemporaryDirectory() as directory:
            (Path(directory) / '.toolchain').mkdir()
            probe = [sys.executable, '-I', '-S', '-c',
                     "import sys; sys.path.insert(0, sys.argv[1]); "
                     "from study_classification.live_uvh_lock import gpu_reservation\n"
                     "try:\n with gpu_reservation(sys.argv[2]): pass\n"
                     "except BlockingIOError: sys.exit(3)", str(ROOT), directory]
            with gpu_reservation(directory):
                self.assertEqual(subprocess.run(probe, timeout=5).returncode, 3)
                with self.assertRaises(BlockingIOError):
                    with gpu_reservation(directory):
                        self.fail('concurrent GPU use')
            self.assertEqual(subprocess.run(probe, timeout=5).returncode, 0)
