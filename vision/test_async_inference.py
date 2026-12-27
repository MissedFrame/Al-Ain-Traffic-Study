"""Owned-request and source-order contracts; no camera, model or real inference."""
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from types import SimpleNamespace
import queue
import unittest
from unittest.mock import Mock, patch

import numpy as np
import torch

import async_inference
from async_inference import OpenVinoRequests, PreparedDetections, ordered_frames
from worker import CapturedFrame


def frame(number):
    return CapturedFrame(number, datetime(2026, 1, 1, tzinfo=timezone.utc),
                         np.full((2, 3, 3), number, dtype=np.uint8))


# A direct CLI defines this name in __main__; importing worker creates a
# different class even though both frame objects have identical fields.
ForeignCapturedFrame = type('CapturedFrame', (), {'__module__': '__main__'})


def foreign_frame(number):
    result = ForeignCapturedFrame()
    result.__dict__.update(frame(number).__dict__)
    return result


class VirtualClock:
    def __init__(self):
        self.now = 100.0
        self.sleeps = []
        self.oversleep = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds + self.oversleep
        self.oversleep = 0.0


class SourceFrames:
    def __init__(self, numbers, clock):
        self.items = deque(frame(number) for number in numbers)
        self.taken = []
        self.clock = clock

    def get(self, timeout):
        if not self.items:
            raise queue.Empty
        item = self.items.popleft()
        self.taken.append((item.frame_id, self.clock()))
        return item


def reader(numbers, clock):
    return SimpleNamespace(frames=SourceFrames(numbers, clock), errors=queue.Queue(),
                           thread=SimpleNamespace(is_alive=lambda: False), offline=True)


class FakeRequest:
    def __init__(self, compiled, index):
        self.compiled = compiled
        self.index = index
        self.latency = 7.0
        self.output = np.zeros((1,), dtype=np.float32)
        self.input = None
        self.ready = False
        self.cancelled = False
        self.start_error = None
        self.wait_error = None
        self.cancel_error = None
        self.completes = True

    def start_async(self, inputs, share_inputs):
        assert share_inputs is True
        self.input = inputs['images']
        self.output[:] = self.input.flat[0]
        self.ready = False
        self.compiled.events.append(('start', int(self.input.flat[0]), self.index))
        if self.start_error:
            raise self.start_error

    def wait_for(self, timeout):
        self.compiled.events.append(('wait', self.index, timeout))
        if self.wait_error:
            raise self.wait_error
        if self.completes:
            self.ready = True
        return self.completes

    def get_output_tensor(self, index):
        assert self.ready
        assert index == 0
        return SimpleNamespace(data=self.output)

    def cancel(self):
        self.cancelled = True
        self.compiled.events.append(('cancel', self.index))
        if self.cancel_error:
            raise self.cancel_error


class FakeCompiled:
    outputs = ('output0',)

    def __init__(self):
        self.requests = []
        self.events = []

    def create_infer_request(self):
        request = FakeRequest(self, len(self.requests))
        self.requests.append(request)
        return request

    def input(self):
        return 'images'


class FakePredictor:
    def __init__(self, compiled, warm=True):
        self.model = SimpleNamespace(compiled=compiled)
        self.done_warmup = warm
        self.post_error = None

    def preprocess(self, images):
        return torch.from_numpy(images[0].astype(np.float32))

    def postprocess(self, outputs, tensor, images):
        self.model.compiled.events.append(('postprocess', int(images[0].flat[0])))
        if self.post_error:
            raise self.post_error
        return [SimpleNamespace(boxes=float(outputs[0].item()))]


class FakeDetector:
    def __init__(self, warm=True):
        self.compiled = FakeCompiled()
        self.predictor = FakePredictor(self.compiled, warm)
        self._model = SimpleNamespace(predictor=self.predictor)
        self.bootstrap_calls = []

    def _predict(self, source):
        self.bootstrap_calls.append(source['frame'])
        self.predictor.done_warmup = True
        return self._create_detection_from_boxes(source, float(source['data'].flat[0]))

    def _create_detection_from_boxes(self, source, boxes):
        return SimpleNamespace(no=source['frame'], pixel=boxes, detections=[])

    def _create_empty_detection(self, source):
        return self._create_detection_from_boxes(source, None)


class OwnedRequestTests(unittest.TestCase):
    def setUp(self):
        self.detector = FakeDetector()
        self.pipeline = OpenVinoRequests(self.detector)
        self.addCleanup(self.pipeline.close)

    def test_requires_three_requests_and_a_bootstrapped_predictor(self):
        for count in (1, 2, True):
            with self.subTest(count=count), self.assertRaises(ValueError):
                OpenVinoRequests(self.detector, count)
        with self.assertRaisesRegex(RuntimeError, 'first real frame'):
            OpenVinoRequests(FakeDetector(warm=False))

    def test_collects_oldest_source_even_when_newer_requests_are_ready(self):
        for number in (1, 2, 3):
            self.pipeline.submit(frame(number))
        requests = self.detector.compiled.requests
        requests[2].ready = requests[1].ready = True
        self.assertFalse(requests[0].ready)
        results = [self.pipeline.postprocess(self.pipeline.collect()) for _ in range(3)]
        self.assertEqual([result.captured.frame_id for result in results], [1, 2, 3])
        self.assertEqual([result.detected.pixel for result in results], [1.0, 2.0, 3.0])
        waits = [event[1] for event in self.detector.compiled.events if event[0] == 'wait']
        self.assertEqual(waits, [0, 1, 2])

    def test_prepare_error_during_replacement_retains_all_live_requests_for_shutdown(self):
        with self.assertRaisesRegex(RuntimeError, 'full inference pipeline'):
            self.pipeline.submit(frame(1), replace_oldest=True)
        for number in (1, 2, 3):
            self.pipeline.submit(frame(number))
        with patch.object(self.detector.predictor, 'preprocess', side_effect=ValueError('bad frame')):
            with self.assertRaisesRegex(ValueError, 'bad frame'):
                self.pipeline.submit(frame(4), replace_oldest=True)
        self.assertEqual([i.captured.frame_id for i in self.pipeline.pending], [1, 2, 3])
        self.pipeline.close()
        self.assertTrue(all(r.cancelled for r in self.detector.compiled.requests))

    def test_field_recycles_input_only_after_the_result_is_consumed(self):
        def prepare(image, spare):
            if spare is None:
                return torch.from_numpy(image.astype(np.float32))
            spare.fill_(int(image.flat[0]))
            return spare

        self.detector.predictor.prepare_field_input = prepare
        pipeline = OpenVinoRequests(self.detector, field_mode=True)
        self.addCleanup(pipeline.close)
        for number in range(1, 4):
            pipeline.submit(frame(number))
        oldest = pipeline.submit(frame(4), replace_oldest=True)
        original = oldest[0].tensor
        second = pipeline.submit(frame(5), replace_oldest=True)
        self.assertIsNone(pipeline.spare_input)
        self.assertEqual(float(original.flatten()[0]), 1.0)
        self.assertEqual(pipeline.postprocess(oldest).detected.pixel, 1.0)
        self.assertIs(pipeline.spare_input, original)
        third = pipeline.submit(frame(6), replace_oldest=True)
        self.assertIs(pipeline.pending[-1].tensor, original)
        self.assertEqual([pipeline.postprocess(item).detected.pixel for item in (second, third)], [2, 3])
        self.assertEqual([pipeline.postprocess(pipeline.collect()).detected.pixel for _ in range(3)], [4, 5, 6])
        pipeline.close()
        self.assertIsNone(pipeline.spare_input)

    def test_capacity_and_input_owners_are_distinct_and_outputs_survive_slot_reuse(self):
        for number in (1, 2, 3):
            self.pipeline.submit(frame(number), conversion_ms=0.5)
        self.assertTrue(self.pipeline.full)
        owners = list(self.pipeline.pending)
        for left, right in ((0, 1), (0, 2), (1, 2)):
            self.assertFalse(np.shares_memory(owners[left].array, owners[right].array))
        for owner in owners:
            self.assertTrue(np.shares_memory(owner.array, owner.tensor.numpy()))
            self.assertIs(owner.request.input, owner.array)
        with self.assertRaisesRegex(RuntimeError, 'capacity'):
            self.pipeline.submit(frame(4))
        collected = self.pipeline.collect()
        copied_output = collected[1][0]
        self.pipeline.submit(frame(4))
        self.assertEqual(float(self.detector.compiled.requests[0].output[0]), 4.0)
        self.assertEqual(float(copied_output.item()), 1.0)
        prepared = self.pipeline.postprocess(collected)
        self.assertEqual(prepared.detected.pixel, 1.0)
        self.assertEqual(prepared.conversion_ms, 0.5)
        self.assertEqual(prepared.stages_ms['forward'], 7.0)

    def test_partial_start_failure_retains_owner_until_cancel_and_drain(self):
        request = self.detector.compiled.requests[0]
        request.start_error = RuntimeError('partial start')
        with self.assertRaisesRegex(RuntimeError, 'partial start'):
            self.pipeline.submit(frame(1))
        self.assertEqual(len(self.pipeline.pending), 1)
        self.assertIs(self.pipeline.pending[0].array, request.input)
        self.pipeline.close()
        self.assertTrue(request.cancelled)
        self.assertEqual(len(self.pipeline.pending), 0)
        with self.assertRaisesRegex(RuntimeError, 'closed'):
            self.pipeline.submit(frame(2))

    def test_oldest_timeout_keeps_owner_for_shutdown(self):
        self.pipeline.submit(frame(1))
        request = self.detector.compiled.requests[0]
        request.completes = False
        with self.assertRaisesRegex(TimeoutError, 'Oldest'):
            self.pipeline.collect()
        self.assertEqual(len(self.pipeline.pending), 1)
        request.completes = True
        self.pipeline.close()
        self.assertTrue(request.cancelled)

    def test_cancel_error_still_waits_for_completion_before_releasing_inputs(self):
        self.pipeline.submit(frame(1))
        request = self.detector.compiled.requests[0]
        request.cancel_error = RuntimeError('request already completed')
        self.pipeline.close()
        self.assertTrue(request.ready)
        self.assertFalse(self.pipeline.pending)

    def test_wait_failure_retains_owner_until_recovery(self):
        previous_owner = async_inference._FAILED_DRAIN_OWNER
        self.addCleanup(setattr, async_inference, '_FAILED_DRAIN_OWNER', previous_owner)
        self.pipeline.submit(frame(1))
        request = self.detector.compiled.requests[0]
        request.wait_error = RuntimeError('wait failed')
        try:
            with self.assertRaisesRegex(RuntimeError, 'ownership retained'):
                self.pipeline.close()
            self.assertIs(async_inference._FAILED_DRAIN_OWNER, self.pipeline)
            self.assertIs(self.pipeline.pending[0].array, request.input)
        finally:
            request.wait_error = None
            self.pipeline.close()

    def test_failed_drain_retains_input_until_a_later_successful_drain(self):
        previous_owner = async_inference._FAILED_DRAIN_OWNER
        self.addCleanup(setattr, async_inference, '_FAILED_DRAIN_OWNER', previous_owner)
        self.pipeline.submit(frame(1))
        request = self.detector.compiled.requests[0]
        request.completes = False
        try:
            with self.assertRaisesRegex(RuntimeError, 'ownership retained'):
                self.pipeline.close()
            self.assertIs(async_inference._FAILED_DRAIN_OWNER, self.pipeline)
            self.assertIs(self.pipeline.pending[0].array, request.input)
        finally:
            request.completes = True
            self.pipeline.close()
        self.assertIsNone(async_inference._FAILED_DRAIN_OWNER)

    def test_prepared_detections_reject_another_source_identity(self):
        captured = frame(7)
        result = object()
        prepared = PreparedDetections(captured, result, {}, 100.0, 0.0)
        self.assertIs(prepared._predict({'frame': 7}), result)
        with self.assertRaisesRegex(RuntimeError, 'another source frame'):
            prepared._predict({'frame': 8})


class OrderedFramesTests(unittest.TestCase):
    def setUp(self):
        self.clock = VirtualClock()
        self.detector = FakeDetector(warm=False)
        self.pipelines = []

    def factory(self, detector, count):
        pipeline = OpenVinoRequests(detector, count)
        self.pipelines.append(pipeline)
        return pipeline

    def iterator(self, source, max_frames=None):
        return ordered_frames(source, self.detector, max_frames, 10, factory=self.factory,
                              clock=self.clock, sleep=self.clock.sleep)

    def bootstrap(self, iterator):
        captured, detector, started_at, _ = next(iterator)
        self.assertIs(detector, self.detector)
        self.assertIsNone(started_at)
        detector._predict({'frame': captured.frame_id, 'data': captured.bgr})
        return captured

    def test_bootstrap_then_refill_before_postprocessing_and_drain_eof_in_order(self):
        source = reader(range(1, 7), self.clock)
        iterator = self.iterator(source)
        self.addCleanup(iterator.close)
        first = self.bootstrap(iterator)
        self.assertEqual(self.pipelines, [])
        self.assertEqual(len(source.frames.taken), 1)
        results = list(iterator)
        self.assertEqual([first.frame_id] + [item[0].frame_id for item in results], list(range(1, 7)))
        self.assertEqual(self.detector.bootstrap_calls, [1])
        self.assertEqual([item[1].detected.pixel for item in results], [2., 3., 4., 5., 6.])
        events = self.detector.compiled.events
        self.assertLess(events.index(('start', 5, 0)), events.index(('postprocess', 2)))
        self.assertTrue(self.pipelines[0].closed)
        self.assertFalse(self.pipelines[0].pending)

    def test_max_frames_counts_bootstrap_and_never_reads_past_limit(self):
        for limit in (1, 3, 7):
            with self.subTest(limit=limit):
                self.detector = FakeDetector(warm=False)
                self.pipelines = []
                source = reader(range(1, 10), self.clock)
                iterator = self.iterator(source, max_frames=limit)
                try:
                    first = self.bootstrap(iterator)
                    results = [first.frame_id] + [item[0].frame_id for item in iterator]
                    self.assertEqual(results, list(range(1, limit + 1)))
                    self.assertEqual([item[0] for item in source.frames.taken], results)
                    if limit == 1:
                        self.assertEqual(self.pipelines, [])
                    else:
                        self.assertTrue(self.pipelines[0].closed)
                        self.assertFalse(self.pipelines[0].pending)
                finally:
                    iterator.close()

    def test_empty_eof_does_not_create_requests(self):
        self.assertEqual(list(self.iterator(reader([], self.clock))), [])
        self.assertEqual(self.detector.compiled.requests, [])

    def test_explicit_materializer_owns_foreign_frame_conversion_for_bootstrap_and_requests(self):
        source = reader([], self.clock)
        originals = [foreign_frame(number) for number in range(1, 6)]
        source.frames.items.extend(originals)
        self.assertNotIsInstance(originals[0], CapturedFrame)
        self.assertFalse(hasattr(originals[0], 'native'))
        converted = []

        def materialize(item):
            self.assertIsInstance(item, ForeignCapturedFrame)
            converted.append(item)
            self.clock.now += .003
            return item

        iterator = ordered_frames(source, self.detector, None, 10, factory=self.factory,
                                  clock=self.clock, sleep=self.clock.sleep,
                                  materialize=materialize)
        self.addCleanup(iterator.close)
        with patch('worker.materialize_frame', side_effect=AssertionError('foreign module converter used')):
            first = next(iterator)
            first[1]._predict({'frame': first[0].frame_id, 'data': first[0].bgr})
            results = [first, *iterator]
        self.assertEqual(len(results), len(originals))
        self.assertEqual(len(converted), len(originals))
        for original, converted_item, result in zip(originals, converted, results):
            self.assertIs(converted_item, original)
            self.assertIs(result[0], original)
            self.assertAlmostEqual(result[3], 3.0, places=6)

    def test_generator_close_cancels_and_drains_other_owned_requests(self):
        iterator = self.iterator(reader(range(1, 8), self.clock))
        self.bootstrap(iterator)
        next(iterator)
        pending = list(self.pipelines[0].pending)
        self.assertEqual(len(pending), 3)
        iterator.close()
        self.assertTrue(all(item.request.cancelled for item in pending))
        self.assertFalse(self.pipelines[0].pending)

    def test_postprocess_failure_cancels_and_drains_inflight_requests(self):
        iterator = self.iterator(reader(range(1, 8), self.clock))
        self.bootstrap(iterator)
        self.detector.predictor.post_error = ValueError('postprocess failed')
        with self.assertRaisesRegex(ValueError, 'postprocess failed'):
            next(iterator)
        self.assertTrue(self.pipelines[0].closed)
        self.assertFalse(self.pipelines[0].pending)
        self.assertTrue(all(request.cancelled for request in self.detector.compiled.requests))

    def test_start_failure_cancels_partially_started_request(self):
        def failing_factory(detector, count):
            pipeline = self.factory(detector, count)
            detector.compiled.requests[0].start_error = RuntimeError('start failed')
            return pipeline
        source = reader(range(1, 5), self.clock)
        iterator = ordered_frames(source, self.detector, None, 10, factory=failing_factory,
                                  clock=self.clock, sleep=self.clock.sleep)
        self.bootstrap(iterator)
        with self.assertRaisesRegex(RuntimeError, 'start failed'):
            next(iterator)
        self.assertTrue(self.detector.compiled.requests[0].cancelled)
        self.assertFalse(self.pipelines[0].pending)

    def test_reader_error_while_refilling_drains_existing_requests(self):
        source = reader(range(1, 8), self.clock)
        iterator = self.iterator(source)
        self.bootstrap(iterator)
        next(iterator)
        source.errors.put(OSError('decode failed'))
        with self.assertRaisesRegex(RuntimeError, 'Video reader failed') as raised:
            next(iterator)
        self.assertIsInstance(raised.exception.__cause__, OSError)
        self.assertTrue(self.pipelines[0].closed)
        self.assertFalse(self.pipelines[0].pending)

    def test_small_oversleep_preserves_absolute_admission_phase(self):
        source = reader(range(1, 7), self.clock)
        iterator = self.iterator(source)
        self.bootstrap(iterator)
        self.clock.oversleep = .01
        list(iterator)
        admission_times = [at - 100.0 for _, at in source.frames.taken]
        for actual, expected in zip(admission_times, [0., .11, .2, .3, .4, .5]):
            self.assertAlmostEqual(actual, expected, places=7)

    def test_long_consumer_pause_has_bounded_recovery_then_resumes_normal_cadence(self):
        source = reader(range(1, 15), self.clock)
        iterator = self.iterator(source)
        self.bootstrap(iterator)
        next(iterator)
        self.clock.now += 10.0
        resumed_at = self.clock.now
        list(iterator)
        after_pause = [at for number, at in source.frames.taken if number >= 6]
        recovery = [at for at in after_pause if abs(at - resumed_at) < 1e-7]
        # One resumed admission plus at most three recovered slots, regardless
        # of the ten-second pause; there is no ten-second catch-up backlog.
        self.assertLessEqual(len(recovery), 4)
        normal = [at for at in after_pause if at - resumed_at > 1e-7]
        self.assertGreaterEqual(len(normal), 3)
        self.assertAlmostEqual(normal[0] - resumed_at, .1, places=7)
        for earlier, later in zip(normal, normal[1:]):
            self.assertAlmostEqual(later - earlier, .1, places=7)


class AsyncWorkerBoundaryTests(unittest.TestCase):
    def test_worker_passes_its_own_materializer_for_a_foreign_entrypoint_frame(self):
        from motion_tracker import MotionTracker
        from worker import run_worker

        clock = VirtualClock()
        detector = FakeDetector(warm=False)
        source = reader([], clock)
        captured = foreign_frame(1)
        source.frames.items.append(captured)
        source.start = lambda: None
        source.close = Mock()
        source.metrics = lambda: {'source_frames_decoded': 1, 'frames_replaced': 0}
        owner_materializer = Mock(side_effect=lambda item: item)
        payloads = []

        def create_iterator(source, detector, max_frames, max_fps, *, materialize):
            self.assertIs(materialize, owner_materializer)
            return ordered_frames(source, detector, max_frames, max_fps,
                                  clock=clock, sleep=clock.sleep, materialize=materialize)

        with NamedTemporaryFile(suffix='.avi') as fixture, \
                patch('worker.LatestFrameReader', return_value=source), \
                patch('worker.materialize_frame', new=owner_materializer), \
                patch('async_inference.ordered_frames', side_effect=create_iterator):
            result = run_worker(fixture.name, offline=True, offline_origin='2026-01-01T00:00:00+00:00', weights=Path('unused.onnx'),
                                session_id='foreign-entrypoint', max_fps=10, max_frames=1,
                                engine='openvino', inference_requests=3, detector=detector,
                                trackers=MotionTracker(), emit=payloads.append)
        self.assertEqual(result, 0)
        owner_materializer.assert_called_once_with(captured)
        source.close.assert_called_once_with()
        self.assertEqual([item['frame_id'] for item in payloads if item['type'] == 'frame'], [1])
        self.assertEqual(detector.bootstrap_calls, [1])

    def test_ordered_tracking_stages_source_pixels_and_study_output_are_preserved(self):
        from motion_tracker import MotionTracker
        from study_classification.pipeline import TRACKER_CONFIG
        from worker import run_worker

        class Study:
            def __init__(self, **kwargs):
                self.sources = []
                self.closed = False

            def submit_frame(self, pixels, metadata):
                self.sources.append((metadata['frame_id'], pixels.copy()))

            def poll_results(self):
                return []

            def snapshot(self):
                return {'enabled': True, 'ready': True, 'state': 'shadow',
                        'reason': 'synthetic_test_only'}

            def close(self):
                self.closed = True

        class RecordingTracker(MotionTracker):
            def __init__(self):
                super().__init__()
                self.completed = []

            def update(self, observations, frame_id, timestamp, ids):
                result = super().update(observations, frame_id, timestamp, ids)
                self.completed.append(frame_id)
                return result

        results = []
        for study_enabled in (False, True):
            clock = VirtualClock()
            detector = FakeDetector(warm=False)
            source = reader(range(1, 7), clock)
            source.start = lambda: None
            closed = []
            source.close = lambda: closed.append(True)
            source.metrics = lambda: {'source_frames_decoded': 6, 'frames_replaced': 0}
            tracker = RecordingTracker()
            study = Study()
            payloads = []

            def create_iterator(source, detector, max_frames, max_fps, *, materialize):
                return ordered_frames(source, detector, max_frames, max_fps,
                                      clock=clock, sleep=clock.sleep, materialize=materialize)

            with NamedTemporaryFile(suffix='.avi') as fixture, \
                    patch('worker.LatestFrameReader', return_value=source), \
                    patch('async_inference.ordered_frames', side_effect=create_iterator), \
                    patch('study_classification.pipeline.TRACKER_CONFIG',
                          {**TRACKER_CONFIG, 'algorithm':'motion_v2'}), \
                    patch('async_inference.time.perf_counter', side_effect=clock):
                code = run_worker(fixture.name, offline=True, offline_origin='2026-01-01T00:00:00+00:00',
                                  weights=Path('unused.onnx'),
                                  session_id='00000000-0000-4000-8000-000000000001',
                                  max_fps=10, max_frames=None, engine='openvino',
                                  inference_requests=3, detector=detector, trackers=tracker,
                                  emit=payloads.append, study_enabled=study_enabled,
                                  study_factory=lambda **kwargs: study)
            self.assertEqual(code, 0)
            self.assertEqual(closed, [True])
            self.assertTrue(study.closed)
            self.assertEqual(tracker.completed, [1, 2, 3, 4, 5, 6])
            frames = [item for item in payloads if item['type'] == 'frame']
            self.assertEqual([item['frame_id'] for item in frames], tracker.completed)
            for item in frames[1:]:
                self.assertEqual(item['stages_ms']['forward'], 7.0)
                self.assertIn('preprocess', item['stages_ms'])
                self.assertIn('postprocess', item['stages_ms'])
            self.assertGreaterEqual(frames[1]['inference_ms'], 299.0)
            if study_enabled:
                self.assertEqual([number for number, _ in study.sources], tracker.completed)
                for number, pixels in study.sources:
                    np.testing.assert_array_equal(pixels, frame(number).bgr)
            else:
                self.assertEqual(study.sources, [])
            results.append([{key: item[key] for key in
                             ('session_id', 'frame_id', 'objects', 'image_jpeg_base64')}
                            for item in frames])
        self.assertEqual(results[0], results[1])


if __name__ == '__main__':
    unittest.main()
