"""CPU checks for opt-in detector overlap, bounded ownership and ordered field voting."""

from contextlib import closing, nullcontext
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, current_thread
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from test_async_inference import FakeDetector, frame
from test_field_worker import FakeCuda, Container, analyze, worker
from vision.field_inference import ordered_detections, overlap_detections
from vision.field_worker import FieldEngine


class LookaheadTests(unittest.TestCase):
    def test_bootstrap_precedes_background_work_and_depth_is_bounded(self):
        running, cancelled = Event(), Event()
        owners, produced, telemetry = [], [], {}

        def source():
            for i in range(10):
                produced.append(i)
                owners.append(current_thread())
                if i == 3:
                    running.set()
                yield i

        with closing(overlap_detections(source(), telemetry, cancelled)) as results:
            self.assertEqual(next(results), 0)
            self.assertEqual(owners, [current_thread()])
            self.assertEqual(next(results), 1)
            self.assertTrue(running.wait(3))
            # The tracker still owns item 1, with at most items 2 and 3 ahead.
            self.assertEqual(produced, [0, 1, 2, 3])
            self.assertEqual(list(results), list(range(2, 10)))
        self.assertEqual(telemetry["detector_prefetch_frames"], 9)
        self.assertEqual(telemetry["detector_prefetch_depth"], 2)
        self.assertGreaterEqual(telemetry["detector_ready_frames"], 1)
        self.assertEqual(len(set(owners[1:])), 1)
        self.assertIsNot(owners[-1], current_thread())
        self.assertFalse(owners[-1].is_alive())

    def test_short_segments_order_and_native_request_lifetimes(self):
        for requests in (2, 3):
            for size in (0, 1, 2, 3, 4, 5, 8, 17):
                with self.subTest(requests=requests, size=size):
                    detector = FakeDetector(warm=False)
                    telemetry = dict(decode_wait_ms=0.0)
                    frames = (frame(i) for i in range(1, size + 1))
                    source = ordered_detections(frames, detector, requests, telemetry)
                    actual = []
                    with closing(overlap_detections(source, telemetry, Event())) as results:
                        for captured, predictor in results:
                            value = predictor._predict(dict(frame=captured.frame_id, data=captured.bgr))
                            actual.append((value.no, value.pixel))
                    self.assertEqual(actual, [(i, float(i)) for i in range(1, size + 1)])
                    self.assertEqual(detector.bootstrap_calls, [1] if size else [])
                    self.assertEqual(telemetry["detector_prefetch_frames"], max(0, size - 1))
                    self.assertFalse(any(r.cancelled for r in detector.compiled.requests))

    def test_tracking_failure_interrupts_blocked_admission_and_joins(self):
        entered, cancelled, closed = Event(), Event(), Event()

        def source():
            try:
                yield 0
                yield 1
                entered.set()
                if not cancelled.wait(3):
                    raise RuntimeError("producer did not receive cancellation")
            finally:
                closed.set()

        with self.assertRaisesRegex(ValueError, "tracker"):
            with closing(overlap_detections(source(), {}, cancelled)) as results:
                self.assertEqual((next(results), next(results)), (0, 1))
                self.assertTrue(entered.wait(3))
                raise ValueError("tracker failed")
        self.assertTrue(closed.is_set())

    def test_detector_exception_propagates_and_cancels_inflight_requests(self):
        detector = FakeDetector()
        detector.predictor.post_error = RuntimeError("postprocess failed")
        telemetry = dict(decode_wait_ms=0.0)
        source = ordered_detections((frame(i) for i in range(1, 20)), detector, 3, telemetry)
        with self.assertRaisesRegex(RuntimeError, "postprocess failed"):
            list(overlap_detections(source, telemetry, Event()))
        self.assertEqual(len(detector.compiled.requests), 3)
        self.assertTrue(all(r.cancelled for r in detector.compiled.requests))


class ParallelFieldTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory())).resolve()

    def task(self, camera, sequence, length, scene=None):
        data = bytes([1]) * length
        path = self.temp / f"{camera}-{sequence}.mp4"
        path.write_bytes(data)
        return dict(
            camera_id=camera, epoch="epoch", sequence=sequence,
            path=str(path), duration_seconds=length / 25, sha256=sha256(data).hexdigest(),
            line=[0, 0.5, 1, 0.5], scene_profile=scene,
        )

    def engine(self, **options):
        main = current_thread()

        def track(captured, detector, tracker, ids, session):
            self.assertIs(current_thread(), main)
            value = detector._predict(dict(frame=captured.frame_id, data=captured.bgr))
            self.assertEqual(value.no, captured.frame_id)
            self.assertEqual(value.pixel, float(captured.bgr[0, 0, 0]))
            return analyze(captured, detector, tracker, ids, session)

        return self.enterContext(closing(FieldEngine(
            FakeDetector(warm=False), FakeCuda(),
            SimpleNamespace(LatestFrameReader=worker.LatestFrameReader, analyze_frame=track),
            SimpleNamespace(open=lambda stream, **kwargs: nullcontext(Container(stream))),
            **options,
        )))

    def test_ten_camera_production_parity_across_segments_and_ordered_uvh_jobs(self):
        serial, baseline, parallel = self.engine(requests=1), self.engine(), self.engine()

        def evidence(row):
            return {k: v for k, v in row.items() if k not in ("session_id", "telemetry", "profile", "scene_profile")}

        for seq, length in enumerate((1, 6, 14)):
            for i in range(10):
                task = self.task(f"cam{i}", seq, length)
                reference = serial.process(task)
                a = baseline.process(task)
                b = parallel.process(dict(task, scene_profile="parallel_precision"))
                self.assertEqual(evidence(reference), evidence(a))
                self.assertEqual(evidence(a), evidence(b))
                self.assertNotIn("detector_prefetch_frames", reference["telemetry"])
                self.assertNotIn("detector_prefetch_frames", a["telemetry"])
                self.assertEqual(b["telemetry"]["detector_prefetch_frames"], length - 1)
                self.assertEqual(b["profile"]["batch_size"], 1)
                self.assertEqual(b["profile"]["requests"], 3)
        self.assertEqual(len({s.session for s in parallel.cameras.values()}), 10)
        self.assertEqual(
            [(t[0], t[2]) for t in baseline.cuda.transactions],
            [(t[0], t[2]) for t in parallel.cuda.transactions],
        )

    def test_serial_detector_keeps_single_owner_and_profile_change_restarts_session(self):
        engine = self.engine(requests=1)
        first = engine.process(self.task("cam", 0, 3))
        other = engine.process(self.task("cam", 1, 4, "parallel_precision"))
        self.assertNotIn("detector_prefetch_frames", other["telemetry"])
        self.assertNotEqual(first["session_id"], other["session_id"])
        self.assertEqual(other["session_break"], "geometry")
        self.assertEqual(other["frames"], 4)

    def test_detection_failure_drops_only_failed_camera_state(self):
        engine = self.engine()
        healthy = engine.process(self.task("healthy", 0, 3, "parallel_precision"))
        engine.detector.predictor.post_error = RuntimeError("bad request")
        with self.assertRaisesRegex(RuntimeError, "bad request"):
            engine.process(self.task("bad", 0, 10, "parallel_precision"))
        self.assertNotIn("bad", engine.cameras)
        self.assertEqual(engine.cameras["healthy"].session, healthy["session_id"])

    def test_overhead_precision_dispatch_is_scoped_to_requested_camera(self):
        engine = self.engine()

        def ordered(source, telemetry, **kwargs):
            for captured in source:
                yield captured, engine.detector

        overhead = Mock()
        overhead.ordered.side_effect = ordered
        with patch("vision.field_overhead.OverheadDetector", return_value=overhead) as constructor:
            a = engine.process(self.task("camA", 0, 8, "overhead"))
            b = engine.process(self.task("camB", 0, 8, "overhead_precision"))
        constructor.assert_called_once()
        self.assertEqual([call.kwargs for call in overhead.ordered.call_args_list], [{}, {"precision": True}])
        self.assertNotIn("detector_prefetch_frames", a["telemetry"])
        self.assertEqual(b["telemetry"]["detector_prefetch_frames"], 7)
        self.assertEqual(a["detector_sha256"], b["detector_sha256"])
