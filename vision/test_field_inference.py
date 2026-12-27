"""CPU-only tests of ordered field votes, continuity, isolated review and wire framing."""

from contextlib import closing, nullcontext, redirect_stderr
from hashlib import sha256
from io import BytesIO, StringIO
from itertools import count
import json
from pathlib import Path
from runpy import run_path
from tempfile import TemporaryDirectory
from threading import Event, current_thread
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image

from test_async_inference import FakeDetector, frame
from test_field_worker import FakeCuda, Container, analyze, worker
from vision.field_inference import DeviceFailure, FieldCuda, ordered_detections
from vision.field_review import CrossingReview
from vision.field_worker import FieldEngine, _compact_pixels, _load_detector, serve, worker_options
from vision.live_uvh_child import serve as child_serve
from vision.motion_tracker import MotionTracker


class Batches(FakeCuda):
    def __init__(self):
        super().__init__()
        self.shapes = []

    def predict_batch(self, frames):
        self.shapes.append(len(frames))
        return [self.predict(f) for f in frames]


class Alternating(Batches):
    def predict(self, frame):
        super().predict(frame)
        label = "Sedan" if frame.elapsed_us // 200000 % 2 == 0 else "Van"
        return [(label, 0.95, box) for _, box in frame.objects.values()]


class FieldInferenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory())).resolve()

    def engine(self, child=None, **options):
        return self.enterContext(
            closing(
                FieldEngine(
                    FakeDetector(),
                    child or Batches(),
                    SimpleNamespace(LatestFrameReader=worker.LatestFrameReader, analyze_frame=analyze),
                    SimpleNamespace(open=lambda stream, **kwargs: nullcontext(Container(stream))),
                    **options,
                )
            )
        )

    def task(self, seq, length, start=None, **options):
        data = bytes([1]) * length
        path = self.temp / f"{seq}-{length}.mp4"
        path.write_bytes(data)
        return (
            dict(
                camera_id="cam01",
                epoch="capture-A",
                sequence=seq,
                path=str(path),
                duration_seconds=length / 25,
                sha256=sha256(data).hexdigest(),
                started_at=start,
                line=[0, 0.5, 1, 0.5],
            )
            | options
        )

    def test_contiguous_time_is_required_even_for_consecutive_sequence_numbers(self):
        first = "2026-12-18T09:00:00+00:00"
        tests = [
            ("2026-12-18T13:00:00.240+04:00", False, None),
            ("2026-12-18T09:00:00.241Z", False, None),
            ("2026-12-18T09:00:10Z", False, "clock_gap"),
            ("2026-12-18T09:00:00.100Z", False, "clock_overlap"),
            ("2026-12-18T09:00:00.240Z", True, "discontinuity"),
            (None, False, "clock_missing"),
        ]
        for stamp, mark, reason in tests:
            with self.subTest(stamp=stamp, discontinuity=mark):
                e = self.engine(batch_size=4)
                a = e.process(self.task(0, 6, first))
                b = e.process(self.task(1, 4, stamp, discontinuity=mark))
                self.assertEqual(b["session_break"], reason)
                self.assertEqual(a["session_id"] == b["session_id"], reason is None)
                self.assertEqual(len(b["events"]), 1 if reason is None else 0)
                self.assertEqual(b["session_frames"], 10 if reason is None else 4)
                if reason is None:
                    self.assertEqual(b["session_started_at"], first)
                    self.assertEqual(b["events"][0]["elapsed_us"], 215000)

    def run_protocol(self, engine, requests):
        output = StringIO()
        with redirect_stderr(StringIO()):
            serve(engine, StringIO("".join(json.dumps(task) + "\n" for task in requests)), output)
        packets = list(map(json.loads, output.getvalue().splitlines()))
        self.assertEqual(packets[0], {"ready": True})
        return packets[1:]

    def test_internal_clock_error_is_permanent_and_isolates_the_segment(self):
        output = self.run_protocol(
            self.engine(),
            [
                self.task(0, 6, source_pts_discontinuity=True),
                self.task(1, 4, start="2026-12-18T09:00:00"),
                self.task(2, 6),
            ],
        )
        self.assertEqual([r["retryable"] for r in output[:2]], [False, False])
        self.assertEqual(output[2]["session_frames"], 6)
        self.assertNotIn("error", output[2])

    def test_dead_child_signals_retry_and_consumes_no_further_cameras(self):
        for error in (BrokenPipeError(), EOFError(), TimeoutError(), ValueError("stale response")):
            with self.subTest(error=type(error)):
                child = Batches()
                engine = self.engine(child, batch_size=4)
                with patch.object(child, "predict_batch", side_effect=error) as fail:
                    replies = self.run_protocol(
                        engine, [self.task(0, 16), self.task(1, 16, camera_id="cam02")]
                    )
                self.assertEqual(len(replies), 1)
                self.assertTrue(replies[0]["retryable"])
                fail.assert_called_once()
                self.assertEqual(engine.cameras, {})

    def test_invalid_votes_are_not_classified_as_corrupt_media(self):
        child = Batches()
        with patch.object(child, "predict", return_value=[["bad"]]):
            packets = self.run_protocol(self.engine(child), [self.task(0, 6)])
        self.assertTrue(packets[0]["retryable"])

    def test_clip_tail_and_cross_camera_parity_for_all_batch_limits(self):
        tasks = [
            self.task(i, n, camera_id=c) for i, n in enumerate([6, 19, 7, 3, 24]) for c in ("cam01", "cam02")
        ]

        def normalized(value):
            return {k: v for k, v in value.items() if k not in {"session_id", "telemetry", "profile"}}

        serial = self.engine()
        reference = [normalized(serial.process(t)) for t in tasks]
        for size in [2, 4, 8]:
            with self.subTest(size=size):
                child = Batches()
                engine = self.engine(child, batch_size=size)
                outputs = [engine.process(t) for t in tasks]
                self.assertEqual([normalized(r) for r in outputs], reference)
                self.assertIn(size, child.shapes)
                self.assertTrue(all(n <= size for n in child.shapes))
                self.assertEqual(
                    [t[0] for t in child.transactions], list(range(1, 1 + len(child.transactions)))
                )
                for result in outputs:
                    stats = result["telemetry"]
                    self.assertGreater(stats["wall_ms"], 0)
                    self.assertGreater(stats["frames_per_second"], 0)
                    self.assertEqual(stats["uvh_bytes"], result["uvh_samples"] * 24 * 32 * 3)
                    self.assertEqual(stats["review_samples"], 0)

    def test_unsampled_review_view_keeps_official_class_and_all_events(self):
        task = self.task(0, 10)
        base = self.engine(batch_size=4).process(task)
        review = self.engine(crossing_review=True, batch_size=4).process(task)
        for key in ("counts", "crossing_counts", "tracks_detail", "events", "uvh_samples"):
            self.assertEqual(base[key], review[key])
        self.assertFalse(base["review_candidates"])
        (candidate,) = review["review_candidates"]
        (view,) = candidate["frames"]
        self.assertEqual(view["matched_class"], "LV")
        self.assertEqual(len(review["tracks_detail"][0]["last_box"]), 4)
        self.assertGreater(review["tracks_detail"][0]["last_box"][3], view["box"][3])
        self.assertEqual(candidate["study_class"], "UNKNOWN")
        self.assertEqual(candidate["track_id"], review["events"][0]["track_id"])
        self.assertEqual(review["telemetry"]["review_samples"], 1)
        self.assertFalse(candidate["conflict"])
        self.assertGreater(view["quality"], 0)
        self.assertEqual(self.engine(crossing_review=True).process(self.task(0, 20))["review_candidates"], [])
        disabled = self.engine(crossing_review=True).process(self.task(0, 10, crossing_review=False))
        self.assertFalse(disabled["review_candidates"])

    def test_evicted_review_frame_recovered_without_changing_votes(self):
        # A larger non-crossing vehicle steals the one-frame cache on frame 10.
        # The useful frame is in the second file, with a nonzero session offset.
        def congested(frame, detector, tracker, ids, session):
            analysis = analyze(frame, detector, tracker, ids, session)
            if frame.frame_id == 10:
                analysis.metadata["objects"].append(
                    dict(
                        label="car",
                        confidence=0.99,
                        confirmed=True,
                        observed=True,
                        track_id=f"{session}:999",
                        box=[0.02, 0.02, 0.98, 0.50],
                    )
                )
            return analysis

        def run():
            engine = self.engine(crossing_review=True, batch_size=4)
            engine.analyze = congested
            engine.process(self.task(0, 6))
            return engine.process(self.task(1, 4))

        cached = run()
        with patch("vision.field_review.MAX_VIEWS", 1):
            recovered = run()
        for key in (
            "counts",
            "crossing_counts",
            "tracks_detail",
            "events",
            "uvh_samples",
            "review_candidates",
        ):
            self.assertEqual(cached[key], recovered[key])
        self.assertEqual(cached["telemetry"]["review_redecoded"], 0)
        for key in ("review_samples", "review_redecoded", "review_eligible"):
            self.assertEqual(recovered["telemetry"][key], 1)

    def test_review_redecode_rejects_changed_source_clock(self):
        finish = CrossingReview.finish

        class MismatchedClock(Container):
            def decode(self, stream):
                for native in super().decode(stream):
                    native.pts += 1
                    yield native

        def changed(review, result, engine, telemetry, media):
            review.retained.clear()
            engine.av.open = lambda stream, **kw: nullcontext(MismatchedClock(stream))
            return finish(review, result, engine, telemetry, media)

        engine = self.engine(crossing_review=True)
        with (
            patch.object(CrossingReview, "finish", new=changed),
            self.assertRaisesRegex(ValueError, "Review source timestamp changed"),
        ):
            engine.process(self.task(0, 10))
        self.assertEqual(engine.cameras, {})

    def test_review_conflict_is_flagged_without_replacing_unknown(self):
        result = self.engine(Alternating(), crossing_review=True, batch_size=4).process(self.task(0, 30))
        (candidate,) = result["review_candidates"]
        self.assertTrue(candidate["conflict"])
        self.assertEqual(candidate["reason"], "conflicting_study_classes")
        self.assertEqual(result["crossing_counts"]["UNKNOWN"], 1)
        self.assertEqual(result["counts"]["UNKNOWN"], 1)

    def test_field_cpu_requests_keep_order_and_drain_final_slots(self):
        for count_ in (2, 3):
            detector = FakeDetector(warm=False)
            stamps = []
            telemetry = {"decode_wait_ms": 0.0}
            with closing(
                ordered_detections(iter(frame(i) for i in range(1, 10)), detector, count_, telemetry)
            ) as it:
                for captured, predictor in it:
                    result = predictor._predict(dict(frame=captured.frame_id, data=captured.bgr))
                    stamps.append((result.no, result.pixel))
            self.assertEqual(stamps, [(i, float(i)) for i in range(1, 10)])
            self.assertEqual(len(detector.compiled.requests), count_)
            self.assertEqual(detector.bootstrap_calls, [1])
            self.assertGreaterEqual(telemetry["decode_wait_ms"], 0)

    def test_next_input_is_staged_before_wait_without_reusing_inflight_storage(self):
        detector = FakeDetector(warm=True)
        events = detector.compiled.events
        preprocess = detector.predictor.preprocess

        def record(images):
            events.append(("prepare", int(images[0].flat[0])))
            return preprocess(images)

        detector.predictor.preprocess = record
        detector.predictor.detach_field_output = lambda output: output.copy()
        source = (frame(i) for i in range(1, 6))
        with closing(ordered_detections(source, detector, 3, {"decode_wait_ms": 0.})) as stream:
            self.assertEqual([p.detected.pixel for _, p in stream], [1, 2, 3, 4, 5])
        self.assertLess(events.index(("prepare", 4)), events.index(("wait", 0, 5000)))
        self.assertLess(events.index(("wait", 0, 5000)), events.index(("start", 4, 0)))
        self.assertEqual(len(detector.compiled.requests), 3)

    def test_warmed_predictor_queues_first_frame_in_each_fresh_clip(self):
        for capacity in (2, 3):
            detector = FakeDetector(warm=True)
            for index, size in enumerate((1, 6), start=1):
                source = (frame(i) for i in range(1, size + 1))
                with closing(ordered_detections(source, detector, capacity, {"decode_wait_ms": 0.})) as it:
                    pixels = [p._predict({"frame": f.frame_id}).pixel for f, p in it]
                self.assertEqual(pixels, list(range(1, size + 1)))
                self.assertEqual(detector.bootstrap_calls, [])
                self.assertEqual(len(detector.compiled.requests), index * capacity)

    def test_production_and_explicit_serial_have_identical_votes_and_tracks(self):
        task = self.task(0, 31)
        child = Batches()
        standard = self.engine(child)
        serial = self.engine(requests=1)
        result = standard.process(task)
        control = serial.process(task)
        self.assertEqual(result["profile"], dict(requests=3, batch_size=1, crossing_review=False, compact_prepare=True))
        self.assertEqual(control["profile"], dict(requests=1, batch_size=1, crossing_review=False))
        self.assertEqual(len(standard.detector.compiled.requests), 3)
        self.assertNotIn("detector_prefetch_frames", result["telemetry"])
        self.assertNotIn("detector_prefetch_frames", control["telemetry"])
        self.assertEqual(len(serial.detector.compiled.requests), 0)
        self.assertEqual(child.shapes, [])
        self.assertEqual(len(child.transactions), result["uvh_samples"])
        self.assertGreater(result["uvh_samples"], 0)
        for key in (
            "frames",
            "tracks_detail",
            "crossings",
            "crossing_counts",
            "counts",
            "uvh_samples",
            "events",
        ):
            self.assertEqual(result[key], control[key])

    def test_field_only_metadata_avoids_annotated_copy(self):
        detector = FakeDetector()
        args = (frame(1), detector, MotionTracker(), count(1), "session")
        plain = worker.analyze_metadata(*args)
        self.assertIsNone(plain.annotated)
        old = worker.analyze_frame(frame(1), detector, MotionTracker(), count(1), "session")
        self.assertIsNotNone(old.annotated)
        self.assertEqual(plain.metadata["objects"], old.metadata["objects"])

    def test_worker_cli_fresh_settings_and_explicit_legacy_opt_out(self):
        base = dict(batch_size=1, requests=3, crossing_review=False)
        for args, profile in (
            ([], dict(base, compact_prepare=True)),
            (["--no-compact-prepare"], base),
            (["--requests", "2"], dict(base, requests=2)),
            (["--requests", "2", "--no-compact-prepare"], dict(base, requests=2)),
            (["--requests", "2", "--compact-prepare"], dict(base, requests=2, compact_prepare=True)),
            (["--batch-size", "4"], dict(base, requests=2, batch_size=4)),
            (["--batch-size", "4", "--requests", "2"], dict(base, requests=2, batch_size=4)),
            (["--detector-backend", "cuda", "--requests", "1"], dict(base, requests=1, detector_backend="cuda")),
        ):
            with self.subTest(args=args):
                result = self.engine(**worker_options(args)).process(self.task(0, 12))
                self.assertEqual(result["profile"], profile)

    def test_worker_node_preserves_sparse_wire_profile_without_inheriting_local_defaults(self):
        node_options = run_path(str(Path(__file__).resolve().parents[1] / "scripts/field-node.py"))["worker_options"]
        base = dict(batch_size=1, requests=3, crossing_review=False)
        for profile in (
            base,
            dict(base, requests=2),
            dict(base, compact_prepare=True),
            dict(base, requests=2, batch_size=4),
            dict(base, requests=1, detector_backend="cuda"),
        ):
            with self.subTest(profile=profile):
                original = profile.copy()
                options = node_options(profile)
                self.assertEqual(options["compact_prepare"], original.get("compact_prepare", False))
                self.assertEqual(profile, original)
                result = self.engine(**options).process(self.task(0, 12))
                self.assertEqual(result["profile"], original)
        for invalid in (None, {}, dict(base, unknown=True)):
            with self.assertRaisesRegex(ValueError, "Unsupported"):
                node_options(invalid)

    def test_compact_worker_matches_pinned_bilinear_rgb_transform(self):
        rng = np.random.default_rng(218)
        full = rng.integers(0, 256, (1080, 1920, 3), dtype=np.uint8)
        for bgr in (full, full[:, ::-2], full[1::2, 1:1902], full[:360, :640], full[:640, :640]):
            with self.subTest(shape=bgr.shape):
                image = bgr.copy()
                expected = Image.fromarray(np.ascontiguousarray(bgr[:, :, ::-1]))
                expected = expected.resize((640, 640), Image.Resampling.BILINEAR)
                payload, height, width = _compact_pixels(bgr)
                self.assertEqual(len(payload), min(bgr.nbytes, 640 * 640 * 3))
                if bgr.nbytes > 640 * 640 * 3:
                    self.assertEqual((height, width), (640, 640))
                    self.assertTrue(payload == expected.tobytes("raw", "BGR"))
                else:
                    self.assertTrue(payload == bgr.tobytes())
                rgb = np.frombuffer(payload, np.uint8).reshape(height, width, 3)[:, :, ::-1]
                actual = Image.fromarray(rgb).resize((640, 640), Image.Resampling.BILINEAR)
                np.testing.assert_array_equal(np.asarray(actual), np.asarray(expected))
                np.testing.assert_array_equal(bgr, image)
        for invalid in (full[:, :, 0], full[:, :, :2], full[:1].astype(np.float32)):
            with self.assertRaisesRegex(ValueError, "BGR8"):
                _compact_pixels(invalid)

    def test_compact_pipeline_prepares_out_of_order_but_scores_in_order_with_bounded_queue(self):
        task = self.task(0, 45)
        baseline = Alternating()
        reference = self.engine(baseline).process(task)
        first, second = (r[2] for r in baseline.transactions[:2])
        child = Alternating()
        engine = self.engine(child, compact_prepare=True)
        prepare, submit, collect = engine._prepare, engine.submit, engine.collect
        waiting, release = Event(), Event()
        threads = set()
        outstanding = peak = 0

        def delayed(images):
            threads.add(current_thread())
            elapsed = images[0][2]
            if elapsed == first:
                waiting.set()
                self.assertTrue(release.wait(5))
            result = prepare(images)
            if elapsed == second:
                self.assertTrue(waiting.wait(5))
                release.set()
            return result

        def enqueue(images):
            nonlocal outstanding, peak
            outstanding += 1
            peak = max(peak, outstanding)
            return submit(images)

        def receive(job, telemetry):
            nonlocal outstanding
            outstanding -= 1
            return collect(job, telemetry)

        with (
            patch.object(engine, "_prepare", new=delayed),
            patch.object(engine, "submit", new=enqueue),
            patch.object(engine, "collect", new=receive),
        ):
            tested = engine.process(task)
        self.assertEqual((len(threads), peak, outstanding), (2, 3, 0))
        self.assertEqual([t[2] for t in baseline.transactions], [t[2] for t in child.transactions])
        self.assertEqual(len({t[3] for t in child.transactions}), 1)
        self.assertFalse(threads.intersection(t[3] for t in child.transactions))
        self.assertEqual(tested["telemetry"]["uvh_batches"], reference["uvh_samples"])
        for key in ("frames", "tracks_detail", "events", "crossing_counts", "uvh_samples", "counts"):
            self.assertEqual(tested[key], reference[key])

    def test_compact_pipeline_drains_submitted_work_on_failure(self):
        engine = self.engine(compact_prepare=True)
        real = engine._prepare
        failed = Event()

        def intermittent(images):
            if not failed.is_set():
                failed.set()
                raise RuntimeError("Preparation failed")
            return real(images)

        with patch.object(engine, "_prepare", new=intermittent):
            with self.assertRaisesRegex(RuntimeError, "Preparation failed"):
                engine.process(self.task(0, 20))
        self.assertFalse(engine.cameras)
        before = len(engine.cuda.transactions)
        done = engine.process(self.task(0, 30, camera_id="cam02"))
        consumed = engine.cuda.transactions[before:]
        self.assertEqual(len(consumed), done["uvh_samples"])
        self.assertEqual({row[1] for row in consumed}, {done["session_id"]})

    def test_profiles_keep_separate_camera_state_and_review(self):
        tasks = [
            self.task(seq, frames, camera_id=f"cam{i:02}")
            for seq, frames in enumerate((10, 7, 4))
            for i in range(1, 11)
        ]
        control = self.engine(crossing_review=True)
        reference = [control.process(task) for task in tasks]
        for profile in (
            dict(requests=2),
            dict(requests=3, compact_prepare=True),
            dict(requests=2, compact_prepare=True),
            dict(requests=1, detector_backend="cuda", compact_prepare=True),
        ):
            with self.subTest(profile=profile):
                engine = self.engine(**profile, crossing_review=True)
                for task, base in zip(tasks, reference, strict=True):
                    result = engine.process(task)
                    self.assertEqual(result["profile"], dict(batch_size=1, crossing_review=True, **profile))
                    for key in ("frames", "session_frames", "tracks_detail", "counts", "events", "uvh_samples"):
                        self.assertEqual(result[key], base[key])
                self.assertEqual(len(engine.cameras), 10)

    def test_warmup_uses_private_tracker_and_no_camera_observations(self):
        engine = self.engine(compact_prepare=True)
        engine.worker.CapturedFrame = worker.CapturedFrame
        engine.warmup()
        self.assertEqual(engine.cameras, {})
        self.assertEqual(len(engine.cuda.transactions), 1)
        done = engine.process(self.task(0, 10))
        self.assertEqual(done["session_frames"], 10)
        self.assertNotEqual(done["session_id"], engine.cuda.transactions[0][1])
        self.assertEqual(done["uvh_samples"] + 1, len(engine.cuda.transactions))

    def test_invalid_detector_and_preparation_profiles_are_rejected(self):
        for bad in (
            dict(detector_backend="auto"),
            dict(detector_backend="cuda", requests=2),
            dict(detector_backend="cuda", requests=1, batch_size=4),
            dict(compact_prepare=1),
            dict(compact_prepare=True, batch_size=4),
            dict(requests=4),
        ):
            with self.subTest(profile=bad), self.assertRaises(ValueError):
                self.engine(**bad)

    def test_field_cpu_streams_only_tuned_for_three_requests_on_large_hosts(self):
        worker_mock = Mock()
        worker_mock._load_otvision.return_value = object(), None, dict(
            execution_provider="OpenVINOCPU", runtime_properties={"precision": "FP32"},
        )
        for cpus, requests, expected in (
            (None, 3, (6, None)), (12, 3, (6, None)), (16, 3, (8, 2)),
            (32, 1, (6, None)), (16, 2, (6, None)),
        ):
            with self.subTest(cpus=cpus, requests=requests), patch("os.cpu_count", return_value=cpus):
                _load_detector(worker_mock, "verified.onnx", requests, "openvino")
                args = worker_mock._load_otvision.call_args.kwargs
                self.assertEqual((args["cpu_threads"], args["cpu_streams"]), expected)
                self.assertEqual(args["inference_requests"], requests)

    def test_cuda_detector_disables_fallback_and_rejects_changed_runtime(self):
        runtime = dict(execution_provider="CUDAExecutionProvider", device="cuda:0", use_tf32=0,
                       fallback_reason=None)
        detector = object()
        worker_mock = Mock()
        worker_mock._load_otvision.return_value = detector, None, runtime
        self.assertIs(_load_detector(worker_mock, "verified.onnx", 1, "cuda"), detector)
        worker_mock._load_otvision.assert_called_once_with(
            "verified.onnx", cpu_threads=1, device="cuda", engine="onnxruntime", input_size=640,
            inference_requests=1, onnx_use_tf32=0, allow_cpu_fallback=False,
        )
        for changed in (
            dict(execution_provider="CPUExecutionProvider"), dict(use_tf32=1),
            dict(fallback_reason="unexpected"), dict(device="cpu"),
        ):
            worker_mock._load_otvision.return_value = detector, None, runtime | changed
            with self.subTest(changed=changed), self.assertRaisesRegex(RuntimeError, "TF32 disabled"):
                _load_detector(worker_mock, "verified.onnx", 1, "cuda")


class BatchProtocolTests(unittest.TestCase):
    def test_in_memory_wire_round_trip_and_id_fence(self):
        recorded = []

        def predict(images):
            recorded.append([image[0, 0].tolist() for image in images])
            return [[(1, ("sedan", 0.95, (0.1, 0.2, 0.8, 0.9)))] for _ in images]

        detector = SimpleNamespace(predict_query_evidence=predict)
        child = FieldCuda(Path.cwd())
        frames = [
            SimpleNamespace(frame_id=i, width=1, height=1, pixels=bytes([i, 2, 3])) for i in (4, 5, 6, 7)
        ]
        child.process = SimpleNamespace(stdin=BytesIO(), stdout=BytesIO())
        with self.assertRaises(ValueError):
            child.predict_batch(frames)
        raw = child.process.stdin.getvalue()
        output = BytesIO()
        child_serve(BytesIO(raw), output, detector)
        header, body = output.getvalue().splitlines()
        self.assertEqual(header, b"ready")
        self.assertEqual(recorded[1], [[3, 2, i] for i in range(4, 8)])
        child.process.stdout = BytesIO(body + b"\n")
        self.assertEqual([row[0][0] for row in child.predict_batch(frames)], ["sedan"] * 4)
        kind, rows = json.loads(body)
        child.process.stdout = BytesIO(json.dumps([kind, list(reversed(rows))]).encode())
        with self.assertRaisesRegex(DeviceFailure, "Stale"):
            child.predict_batch(frames)
        with self.assertRaises(EOFError):
            child_serve(BytesIO(raw[:-1]), BytesIO(), detector)
        with self.assertRaises(ValueError):
            child_serve(BytesIO(b'["field_batch",[]]\n'), BytesIO(), detector)


if __name__ == "__main__":
    unittest.main()
