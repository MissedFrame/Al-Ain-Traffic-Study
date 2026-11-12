"""Ordering, backpressure, failure and shutdown checks without a camera/model."""
import threading
import time
import unittest

from frame_publisher import FramePublisher


class FramePublisherTests(unittest.TestCase):
    def test_output_rate_uses_high_resolution_clock_on_windows(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        import math
        clock = SimpleNamespace(now=100.0)
        emitted = []
        def encode(item):
            clock.now += 1 / 30
            return {"frame_id": item}
        with patch('frame_publisher.time.perf_counter', side_effect=lambda:clock.now), patch('frame_publisher.time.monotonic', side_effect=lambda:math.floor(clock.now * 64) / 64):
            publisher = FramePublisher(encode, emitted.append)
            for i in range(20):
                publisher.submit(i)
            publisher.close()
        self.assertAlmostEqual(emitted[-1]['inference_fps'], 30, places=2)

    def test_clean_eof_drains_all_results_in_order(self):
        emitted = []
        publisher = FramePublisher(lambda item: {"frame_id": item}, emitted.append)
        for index in range(20):
            publisher.submit(index)
        publisher.close()
        self.assertEqual([item["frame_id"] for item in emitted], list(range(20)))
        self.assertEqual(emitted[0]["inference_fps"], 0)
        self.assertFalse(publisher._thread.is_alive())
        publisher.close()
        with self.assertRaisesRegex(RuntimeError, 'stopped'):
            publisher.submit(20)

    def test_full_queue_blocks_instead_of_replacing_analyzed_frames(self):
        entered, release, submitted = threading.Event(), threading.Event(), threading.Event()
        emitted = []
        def encode(item):
            if item == 0:
                entered.set()
                if not release.wait(2):
                    raise RuntimeError("test release timeout")
            return {"frame_id": item}
        publisher = FramePublisher(encode, emitted.append)
        producer = None
        try:
            publisher.submit(0)
            self.assertTrue(entered.wait(1))
            publisher.submit(1)
            producer = threading.Thread(target=lambda: (publisher.submit(2), submitted.set()))
            producer.start()
            self.assertFalse(submitted.wait(.1))
            self.assertEqual(publisher._queue.qsize(), 1)
            release.set()
            self.assertTrue(submitted.wait(1))
            producer.join(1)
            publisher.close()
            self.assertEqual([item["frame_id"] for item in emitted], [0, 1, 2])
        finally:
            release.set()
            publisher.abort()
            if producer:
                producer.join(1)

    def test_output_queue_wait_is_attached_before_encoding_and_includes_backpressure(self):
        entered, release, submitted = threading.Event(), threading.Event(), threading.Event()
        emitted = []
        class Frame:
            def __init__(self,index):
                self.metadata={'frame_id':index,'stages_ms':{}}
        def encode(frame):
            if frame.metadata['frame_id']==0:
                entered.set()
                if not release.wait(2):
                    raise RuntimeError('test release timeout')
            return {'frame_id':frame.metadata['frame_id'],
                    'stages_ms':dict(frame.metadata['stages_ms'])}
        publisher=FramePublisher(encode,emitted.append)
        producer=None
        try:
            publisher.submit(Frame(0))
            self.assertTrue(entered.wait(1))
            publisher.submit(Frame(1))
            producer=threading.Thread(target=lambda:(publisher.submit(Frame(2)),submitted.set()))
            producer.start()
            self.assertFalse(submitted.wait(.1))
            release.set()
            self.assertTrue(submitted.wait(1))
            producer.join(1)
            publisher.close()
            self.assertEqual([item['frame_id'] for item in emitted],[0,1,2])
            queue_wait=emitted[-1]['stages_ms']['output_queue_wait']
            self.assertGreater(queue_wait,50.0)
        finally:
            release.set()
            publisher.abort()
            if producer:
                producer.join(1)

    def test_encoder_and_stdout_failures_reach_producer_and_shutdown(self):
        for fail_at in ("encode", "emit"):
            with self.subTest(fail_at=fail_at):
                def fail(_):
                    raise OSError("deliberate output failure")
                publisher = FramePublisher(fail if fail_at == "encode" else lambda x: {},
                                           fail if fail_at == "emit" else lambda x: None)
                publisher.submit(0)
                publisher._thread.join(1)
                with self.assertRaisesRegex(RuntimeError, "deliberate output failure"):
                    publisher.submit(1)
                with self.assertRaisesRegex(RuntimeError, "deliberate output failure"):
                    publisher.close(timeout=.1)
                self.assertFalse(publisher._thread.is_alive())

    def test_blocked_writer_has_bounded_shutdown_and_can_be_released(self):
        entered, release = threading.Event(), threading.Event()
        def emit(_):
            entered.set()
            release.wait(3)
        publisher = FramePublisher(lambda x: {}, emit)
        try:
            publisher.submit(0)
            self.assertTrue(entered.wait(1))
            started = time.monotonic()
            with self.assertRaisesRegex(RuntimeError, "did not stop"):
                publisher.close(timeout=.05)
            self.assertLess(time.monotonic() - started, 1.5)
        finally:
            release.set()
            publisher.abort()
        self.assertFalse(publisher._thread.is_alive())
