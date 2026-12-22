"""Recording comparison lifecycle, tensor ownership and ordering. No camera or GPU."""
from concurrent.futures import CancelledError
from queue import Queue
from tempfile import TemporaryDirectory
from threading import Event, current_thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
import torch

from recording_lookahead import ordered_frames


def source(*ids):
    reader = SimpleNamespace(offline=True, simulate_live=False, frames=Queue(), errors=Queue(),
                             ended=Event(), stop_event=Event())
    for index in ids:
        reader.frames.put(SimpleNamespace(frame_id=index, bgr=np.full((index + 1, 4, 3), index, np.uint8)))
    reader.ended.set()
    return reader


class Predictor:
    def __init__(self):
        self.device = torch.device('cpu')
        self.imgsz = [1280, 1280]
        self.args = SimpleNamespace(rect=False)
        self.options = {'use_tf32': '0'}
        session = SimpleNamespace(get_providers=lambda: ['CUDAExecutionProvider'],
                                  get_provider_options=lambda: {'CUDAExecutionProvider': self.options})
        self.model = SimpleNamespace(onnx=True, fp16=False, dynamic=False, pt=False, stride=32, session=session)
        self.done_warmup = False
        self.prepared = []
        self.third = Event()
        self.fail = None
        self.bad_shape = False

    def preprocess(self, images):
        self.done_warmup = True
        index = int(images[0][0, 0, 0])
        self.prepared.append((index, current_thread(), hasattr(self.model, 'session')))
        if index == 3:
            self.third.set()
        if index == self.fail:
            raise ValueError('Preparation failed')
        size = 640 if self.bad_shape else 1280
        tensor = torch.empty((1, 3, size, size))
        tensor[0, 0, 0, 0] = index
        return tensor


class RecordingLookaheadTests(unittest.TestCase):
    def setUp(self):
        self.original = Predictor()
        self.model = SimpleNamespace(predictor=self.original)
        self.detector = SimpleNamespace(_model=self.model)

    def tearDown(self):
        self.assertIs(self.model.predictor, self.original)
        for _, thread, _ in self.original.prepared:
            if thread != current_thread():
                self.assertFalse(thread.is_alive())

    def consume(self, frame):
        tensor = self.model.predictor.preprocess([frame.bgr.copy()])
        self.assertEqual(tensor[0, 0, 0, 0], frame.frame_id)

    def test_serial_default_and_single_frame_do_not_spawn_a_thread(self):
        for enabled, count in ((False, 3), (True, 1)):
            opts = {'enabled': True} if enabled else {}
            with ordered_frames(source(1, 2, 3), self.detector, count, **opts) as frames:
                for frame in frames:
                    self.consume(frame)
            self.assertEqual(self.original.prepared, [(i, current_thread(), True) for i in range(1, count + 1)])
            self.original.prepared.clear()

    def test_one_future_only_and_cpu_never_gets_onnx_session(self):
        reader = source(1, 2, 3, 4, 5)
        with ordered_frames(reader, self.detector, 4, enabled=True) as frames:
            for index, frame in enumerate(frames, 1):
                self.assertEqual(index, frame.frame_id)
                if index == 2:
                    self.assertTrue(self.original.third.wait(2))
                    self.assertEqual(reader.frames.qsize(), 2)
                self.consume(frame)
        self.assertEqual(reader.frames.qsize(), 1)
        first, *rest = self.original.prepared
        self.assertEqual(first, (1, current_thread(), True))
        self.assertEqual([idx for idx, _, _ in rest], [2, 3, 4])
        self.assertEqual(len({thread for _, thread, _ in rest}), 1)
        self.assertTrue(all(thread != current_thread() and not session for _, thread, session in rest))

    def test_pinned_transform_is_bit_identical_across_source_sizes(self):
        # Exercise the actual letterbox, channel order and FP32 scaling with
        # a model-free predictor. No weight download or inference is needed.
        with TemporaryDirectory() as config, patch.dict('os.environ', {
            'YOLO_CONFIG_DIR': config, 'YOLO_AUTOINSTALL': 'false',
        }):
            from ultralytics.models.yolo.detect import DetectionPredictor
            predictor = object.__new__(DetectionPredictor)
            predictor.__dict__.update(vars(self.original))
            predictor.done_warmup = True
            self.model.predictor = self.original = predictor
            reader = source()
            rng = np.random.default_rng(724)
            for index, (height, width) in enumerate(((360, 640), (243, 358), (317, 150)), 1):
                bgr = rng.integers(0, 256, size=(height, width, 3), dtype=np.uint8)
                reader.frames.put(SimpleNamespace(frame_id=index, bgr=bgr))
            with torch.inference_mode(), ordered_frames(reader, self.detector, 3, enabled=True) as frames:
                for frame in frames:
                    actual = self.model.predictor.preprocess([frame.bgr])
                    self.assertTrue(torch.equal(actual, self.original.preprocess([frame.bgr])))

    def test_rejects_incompatible_profile_and_missing_warmup(self):
        for field in ('tf32', 'half', 'shape', 'warmup'):
            self.original = self.model.predictor = Predictor()
            if field == 'tf32':
                self.original.options['use_tf32'] = '1'
            elif field == 'half':
                self.original.model.fp16 = True
            elif field == 'shape':
                self.original.bad_shape = True
            with self.subTest(field=field), self.assertRaises(RuntimeError):
                with ordered_frames(source(1, 2), self.detector, 2, enabled=True) as frames:
                    for frame in frames:
                        if field != 'warmup':
                            self.consume(frame)
            self.assertIs(self.model.predictor, self.original)

    def test_refuses_live_input_bad_count_and_untyped_flag(self):
        for count, enabled, offline in ((True, False, True), (0, True, True), (1, 1, True), (1, True, False)):
            reader = source(1)
            reader.offline = offline
            with self.assertRaises(ValueError), ordered_frames(reader, self.detector, count, enabled=enabled):
                self.fail('Invalid setup must not start')

    def test_missing_reused_or_wrong_input_fails_closed(self):
        for case, error in (('wrong', 'different'), ('twice', 'twice'), ('skipped', 'not consumed')):
            with self.subTest(case=case), self.assertRaisesRegex(RuntimeError, error):
                with ordered_frames(source(1, 2), self.detector, 2, enabled=True) as frames:
                    self.consume(next(frames))
                    frame = next(frames)
                    if case == 'wrong':
                        self.model.predictor.preprocess([frame.bgr + 1])
                    elif case == 'twice':
                        self.consume(frame)
                        self.consume(frame)
                    else:
                        next(frames)
            self.assertIs(self.model.predictor, self.original)

    def test_producer_failure_and_early_eof_propagate(self):
        self.original.fail = 2
        with self.assertRaisesRegex(ValueError, 'Preparation failed'):
            with ordered_frames(source(1, 2), self.detector, 2, enabled=True) as frames:
                for frame in frames:
                    self.consume(frame)
        self.original.fail = None
        for reader, error in ((source(1), 'ended before'), (source(1, 3), 'frame order')):
            with self.assertRaisesRegex(RuntimeError, error):
                with ordered_frames(reader, self.detector, 2, enabled=True) as frames:
                    for frame in frames:
                        self.consume(frame)

    def test_decoder_error_preserves_cause(self):
        reader = source(1)
        with self.assertRaisesRegex(RuntimeError, 'decoder failed') as caught:
            with ordered_frames(reader, self.detector, 2, enabled=True) as frames:
                self.consume(next(frames))
                reader.errors.put(OSError('Broken stream'))
                next(frames)
        self.assertIsInstance(caught.exception.__cause__, OSError)

    def test_cancellation_and_early_exit_interrupt_a_wait_for_more_frames(self):
        stop = Event()
        with self.assertRaises(CancelledError):
            with ordered_frames(source(1, 2), self.detector, 2, enabled=True, cancelled=stop.is_set) as frames:
                self.consume(next(frames))
                stop.set()
                next(frames)
        reader = source(1, 2)
        reader.ended.clear()
        with self.assertRaisesRegex(ValueError, 'Consumer stopped'):
            with ordered_frames(reader, self.detector, 3, enabled=True) as frames:
                self.consume(next(frames))
                self.consume(next(frames))
                raise ValueError('Consumer stopped')


if __name__ == '__main__':
    unittest.main()
