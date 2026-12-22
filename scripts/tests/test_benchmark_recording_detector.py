"""Sealed replay evidence and phase telemetry without a camera or GPU."""

from hashlib import sha256
import gzip
import json
from pathlib import Path
from queue import Queue
import runpy
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import vision


BENCHMARK = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'benchmark-recording-detector.py'))


def observation(track_id, *, label='car', box=None):
    return {'track_id': track_id, 'label': label, 'confirmed': True, 'observed': True,
            'box': [0.1, 0.2, 0.3, 0.4] if box is None else box}


class DetectorBenchmarkTests(unittest.TestCase):
    def test_comparison_separates_id_label_and_box_drift(self):
        sign = BENCHMARK['frame_signature']
        base = sign([observation('1'), observation('2')])
        self.assertEqual(base, sign([observation('2'), observation('1')]))
        varied = [sign([observation('1'), observation('3')]),
                  sign([observation('1'), observation('2', label='bus')]),
                  sign([observation('1'), observation('2', box=[0.1, 0.2, 0.3, 0.5])])]
        self.assertEqual(BENCHMARK['compare_frames']([base] * 3, varied),
                         {'track_ids': 1, 'identity_label_or_state': 2, 'identity_label_state_or_box': 3})

    def test_saved_prefix_checks_whole_file_hash_and_native_clock(self):
        run = {'session_id': 'bench', 'time_base_num': 1, 'time_base_den': 25, 'first_pts': 1}
        ready = {'type': 'ready', 'session_id': run['session_id']}
        frames = [{'type': 'frame', 'session_id': run['session_id'], 'frame_id': i,
                   'source_time': {'pts': i, 'time_base_num': 1, 'time_base_den': 25},
                   'objects': [observation('bench:1')]} for i in (1, 2)]
        with TemporaryDirectory() as directory:
            path = (Path(directory) / 'worker.ndjson').resolve()
            data = ('\n'.join(json.dumps(row) for row in (ready, *frames)) + '\n').encode()
            path.write_bytes(data)
            run['worker_trace_sha256'] = sha256(data).hexdigest()
            clocks, _ = BENCHMARK['saved_trace'](path, run, 1)
            self.assertEqual(clocks, [(1, 1, 25)])
            path.write_bytes(data + b' ')
            with self.assertRaisesRegex(ValueError, 'differs from the sealed'):
                BENCHMARK['saved_trace'](path, run, 1)
            run['first_pts'] = 0
            with self.assertRaisesRegex(ValueError, 'native recording timeline'):
                BENCHMARK['saved_trace'](path, run, 1)
            run['first_pts'] = 1
            path.with_suffix('.ndjson.gz').write_bytes(gzip.compress(data))
            with self.assertRaisesRegex(ValueError, 'Ambiguous'):
                BENCHMARK['saved_trace'](path, run, 1)
            path.rename(path.parent / 'legacy-copy')
            self.assertEqual(BENCHMARK['saved_trace'](path, run, 1)[0], clocks)

    def test_benchmark_requires_recorded_native_pts_and_reports_all_phases(self):
        clock = {'pts': 17, 'time_base_num': 1, 'time_base_den': 25}
        run = {'session_id': 'bench', 'origin': 'ignored', 'origin_kind': 'test', 'source_epoch': 'bench:source'}
        frames = Queue()
        frames.put(SimpleNamespace(frame_id=1, source_time=clock))
        reader = SimpleNamespace(frames=frames, errors=Queue(), ended=Event(), start=lambda: None,
                                 metrics=lambda: {'frames_replaced': 0}, close=lambda: None)
        predictor = SimpleNamespace(model=SimpleNamespace(session=SimpleNamespace(get_provider_options=lambda:
            {'CUDAExecutionProvider': {'use_tf32': '1'}})), results=[SimpleNamespace(speed={
                'preprocess': 1, 'inference': 2, 'postprocess': 3})])

        def add_callback(_name, callback):
            predictor.callback = callback

        def analyze(*_args):
            predictor.callback(predictor)
            return SimpleNamespace(metadata={'stages_ms': {'tracking': 4, 'annotate': 5},
                                             'objects': [observation('bench:1')]})

        predictor.add_callback = add_callback
        detection = SimpleNamespace(_model=SimpleNamespace(predictor=predictor))
        runtime = {'use_tf32': 1, 'fallback_reason': None}
        worker = SimpleNamespace(RECORDING_TRACKER_PROFILE='test',
                                 _load_otvision=lambda *_a, **_k: (detection, None, runtime),
                                 LatestFrameReader=lambda *_a, **_k: reader, analyze_frame=analyze)
        with patch.object(vision, 'worker', worker, create=True):
            result, frame_signatures = BENCHMARK['benchmark_profile']('tf32', 'media', 'weights', run, [(17, 1, 25)], None)
            self.assertEqual(len(frame_signatures), 1)
            self.assertEqual(result['stage_ms']['ort_inference_including_transfers']['p95'], 2)
            self.assertEqual(result['confirmed_ids_by_last_label'], {'car': 1})
            frames.put(SimpleNamespace(frame_id=1, source_time=clock))
            with self.assertRaisesRegex(ValueError, 'differs from the saved timeline'):
                BENCHMARK['benchmark_profile']('tf32', 'media', 'weights', run, [(18, 1, 25)], None)


if __name__ == '__main__':
    unittest.main()
