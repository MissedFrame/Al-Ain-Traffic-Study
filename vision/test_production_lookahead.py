"""Offline worker integration with synthetic frames and a model-free CPU transform."""
from contextlib import nullcontext
from datetime import datetime, timezone
from fractions import Fraction
from hashlib import sha256
import logging
from pathlib import Path
from queue import Queue
from threading import Event, Timer, current_thread
from time import perf_counter, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

import worker


class _Predictor:
    def __init__(self):
        self.device = SimpleNamespace(type='cpu')
        self.imgsz = [1280, 1280]
        self.args = SimpleNamespace(rect=False)
        session = SimpleNamespace(get_providers=lambda: ['CUDAExecutionProvider'],
                                  get_provider_options=lambda: {'CUDAExecutionProvider': {'use_tf32': '0'}})
        self.model = SimpleNamespace(onnx=True, fp16=False, dynamic=False, pt=False, stride=32, session=session)
        self.done_warmup = False
        self.transforms = []

    def preprocess(self, images):
        self.done_warmup = True
        index = int(images[0][0, 0, 0])
        self.transforms.append((index, current_thread()))
        return SimpleNamespace(index=index, device=self.device, dtype='float32', shape=(1, 3, 1280, 1280),
                               is_contiguous=lambda: True)


class _Container:
    def __init__(self, size):
        self.size = size
        self.streams = SimpleNamespace(video=[SimpleNamespace()])

    def decode(self, stream):
        for i in range(self.size):
            yield SimpleNamespace(pts=17 + i, time_base=Fraction(1, 25),
                                  to_ndarray=lambda format, i=i: np.full((32, 48, 3), i + 1, np.uint8))


class ProductionLookaheadTests(unittest.TestCase):
    def run_recording(self, size, *, emit=None, **options):
        model = Path(__file__)
        predictor = _Predictor()
        detector = SimpleNamespace(_model=SimpleNamespace(predictor=predictor))
        tracker = SimpleNamespace(config=dict(worker.RECORDING_TRACKER_SETTINGS), algorithm='motion_v2')
        runtime = dict(device='cuda:0', execution_provider='CUDAExecutionProvider', use_tf32=0)
        self.messages = []
        self.admissions = []
        self.transforms = predictor.transforms

        def analyze(frame, actual_detector, actual_tracker, ids, session):
            self.admissions.append(worker.time.perf_counter())
            self.assertIs(actual_detector, detector)
            self.assertIs(actual_tracker, tracker)
            active = detector._model.predictor
            self.assertEqual(active.preprocess([frame.bgr]).index, frame.frame_id)
            data = dict(type='frame', frame_id=frame.frame_id, source_time=frame.source_time,
                        stages_ms=dict(getattr(active, 'stages_ms', {})))
            return worker.AnalyzedFrame(data, frame.bgr, perf_counter())

        settings = dict(offline=True, offline_origin='2026-01-01T00:00:00Z', weights=model, session_id='recording',
                        max_fps=10000, max_frames=None, device='cuda', engine='onnxruntime', input_size=1280,
                        tracker_profile=worker.RECORDING_TRACKER_PROFILE, pipelined_output=True,
                        recording_model_sha256=sha256(model.read_bytes()).hexdigest(),
                        av_module=SimpleNamespace(open=lambda *a, **kw: nullcontext(_Container(size))),
                        recording_lookahead=True, emit=emit or self.messages.append)
        torch = SimpleNamespace(float32='float32', inference_mode=nullcontext)
        log = logging.getLogger('ultralytics')
        try:
            with (patch.object(log, 'addHandler'), patch.object(log, 'setLevel'),
                  patch.object(worker.cv2, 'setNumThreads'), patch.dict('sys.modules', {'torch': torch}),
                  patch.object(worker, '_load_otvision', return_value=(detector, tracker, runtime)),
                  patch.object(worker, 'analyze_frame', side_effect=analyze)):
                self.assertEqual(worker.run_worker(str(model), **(settings | options)), 0)
        finally:
            self.assertIs(detector._model.predictor, predictor)
            self.assertFalse(any(thread.is_alive() for _, thread in self.transforms if thread != current_thread()))
        return self.messages[1:]

    def test_flag_is_opt_in_and_restricted_to_cuda_recordings(self):
        argv = ['--input-file', __file__, '--session-id', 'test']
        self.assertFalse(worker.build_parser().parse_args(argv).recording_lookahead)
        with patch.object(worker, 'run_worker', return_value=0) as run:
            worker.main(argv + ['--recording-lookahead'])
        self.assertTrue(run.call_args.kwargs['recording_lookahead'])
        for options in (dict(tracker_profile='standard'), dict(device='cpu', engine='openvino'),
                        dict(offline_realtime=True), dict(recording_lookahead=1), dict(study_enabled=True)):
            with self.subTest(options=options), self.assertRaisesRegex(worker.WorkerError, 'Recording lookahead'):
                self.run_recording(1, **options)

    def test_ordered_jpegs_preserve_serial_frames_and_timestamps(self):
        def stable(frames):
            return [(row['frame_id'], row['source_time'], row['image_jpeg_base64']) for row in frames]

        expected = stable(self.run_recording(8, recording_lookahead=False))
        self.assertNotIn('recording_lookahead', self.messages[0])
        profile = self.messages[0]['recording_analysis_profile']

        def slow_output(row):
            sleep(.002)
            self.messages.append(row)

        actual = self.run_recording(8, emit=slow_output)
        self.assertTrue(self.messages[0]['recording_lookahead'])
        self.assertEqual(profile, self.messages[0]['recording_analysis_profile'])
        self.assertEqual(len(actual), 8)
        self.assertEqual(stable(actual), expected)
        self.assertTrue(all(row['frames_replaced'] == 0 for row in actual))
        self.assertTrue(all('preprocess' in row['stages_ms'] for row in actual[1:]))
        self.assertIs(self.transforms[0][1], current_thread())
        self.assertTrue(all(thread != current_thread() for _, thread in self.transforms[1:]))

    def test_clean_eof_and_upper_bound_never_prepare_past_the_limit(self):
        for size, limit in ((0, None), (1, None), (3, 9), (8, 1), (8, 4)):
            with self.subTest(size=size, limit=limit):
                rows = self.run_recording(size, max_frames=limit)
                expected = list(range(1, min(size, limit or size) + 1))
                self.assertEqual([row['frame_id'] for row in rows], expected)
                self.assertEqual([idx for idx, _ in self.transforms], expected)

    def test_serial_output_also_respects_the_admission_cap(self):
        clock = SimpleNamespace(now=100.0)
        clock.perf_counter = lambda: clock.now
        clock.sleep = lambda delay: setattr(clock, 'now', clock.now + max(delay, 1e-6))
        with patch.object(worker, 'time', clock):
            self.run_recording(4, max_fps=50, pipelined_output=False)
        self.assertAlmostEqual(self.admissions[-1] - self.admissions[0], .06, places=5)

    def stalled_reader(self):
        reader = SimpleNamespace(offline=True, simulate_live=False, frames=Queue(), errors=Queue(),
                                 ended=Event(), stop_event=Event(), start=lambda: None,
                                 metrics=lambda: dict(source_frames_decoded=2, frames_replaced=0))
        for i in (1, 2):
            reader.frames.put(worker.CapturedFrame(i, datetime.now(timezone.utc), np.full((32, 48, 3), i, np.uint8)))
        reader.close = reader.stop_event.set
        timeout = Timer(2.0, reader.ended.set)
        timeout.start()
        self.addCleanup(timeout.cancel)
        self.enterContext(patch.object(worker, 'LatestFrameReader', return_value=reader))
        return reader

    def test_stop_drains_publisher_and_wakes_pending_input(self):
        reader = self.stalled_reader()
        stop = Event()

        def output(row):
            self.messages.append(row)
            if row.get('frame_id') == 2:
                stop.set()

        with patch.object(worker.os, 'read', side_effect=lambda *a: stop.wait(1.5)):
            frames = self.run_recording(2, stop_on_stdin=True, emit=output)
        self.assertEqual([row['frame_id'] for row in frames], [1, 2])
        self.assertTrue(reader.stop_event.is_set())
        self.assertFalse(reader.ended.is_set())

    def test_output_failure_interrupts_wait_for_next_input(self):
        reader = self.stalled_reader()

        def output(row):
            if row.get('frame_id') == 2:
                raise OSError('writer failed')

        with self.assertRaisesRegex(RuntimeError, 'writer failed'):
            self.run_recording(2, emit=output)
        self.assertTrue(reader.stop_event.is_set())
        self.assertFalse(reader.ended.is_set())

    def test_decoder_error_during_wait_is_not_silent_eof(self):
        reader = self.stalled_reader()

        def output(row):
            if row.get('frame_id') == 2:
                reader.errors.put(OSError('input corrupted'))
                reader.ended.set()

        with self.assertRaisesRegex(RuntimeError, 'input corrupted'):
            self.run_recording(2, emit=output)
        self.assertTrue(reader.stop_event.is_set())


if __name__ == '__main__':
    unittest.main()
