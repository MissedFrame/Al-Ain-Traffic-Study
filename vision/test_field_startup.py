"""The CPU detector may load while the UVH child starts. No work may escape before both are ready."""
from contextlib import ExitStack
import unittest
from unittest.mock import patch

from vision import field_worker


class StartupTests(unittest.TestCase):
    def prepare(self):
        stack = self.enterContext(ExitStack())
        order = []
        child = stack.enter_context(patch.object(field_worker, 'FieldCuda')).return_value
        for key in ('launch','wait_ready','start','close'):
            getattr(child, key).side_effect = lambda key=key: order.append(key)
        stack.enter_context(patch.object(field_worker, 'verified_detector', return_value=('local', 'a' * 64)))
        loader = stack.enter_context(patch.object(field_worker, '_load_detector'))
        loader.side_effect = lambda *args: order.append('detector') or object()
        stack.enter_context(patch('backend.src.traffic_api.field_transport.signature', return_value='digest'))
        engine = stack.enter_context(patch.object(field_worker, 'FieldEngine')).return_value
        engine.warmup.side_effect = lambda: order.append('warmup')
        return order, child, loader

    def test_openvino_overlaps_but_waits_before_warmup(self):
        order, _, _ = self.prepare()
        engine = field_worker.load_engine()
        self.assertEqual(engine.provenance['detector_sha256'], 'a' * 64)
        self.assertEqual(order, ['launch', 'detector', 'wait_ready', 'warmup'])

    def test_cuda_detector_never_starts_before_reservation(self):
        order, _, _ = self.prepare()
        field_worker.load_engine(requests=1, detector_backend='cuda')
        self.assertEqual(order, ['start', 'detector', 'warmup'])

    def test_cpu_compile_error_closes_early_child(self):
        order, _, loader = self.prepare()
        loader.side_effect = RuntimeError('compile')
        with self.assertRaisesRegex(RuntimeError, 'compile'):
            field_worker.load_engine()
        self.assertEqual(order, ['launch', 'close'])

    def test_no_engine_after_gpu_refusal(self):
        order, child, _ = self.prepare()
        child.wait_ready.side_effect = BlockingIOError('GPU in use')
        with self.assertRaisesRegex(BlockingIOError, 'GPU in use'):
            field_worker.load_engine()
        self.assertEqual(order, ['launch', 'detector', 'close'])
