"""CPU-only overhead scene checks with synthetic OpenVINO request slots."""

from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import numpy as np

import test_field_worker as fixture
from vision import field_overhead as aerial


def box(x, y=30, w=10, h=20, conf=.8, label="car"):
    return NS(x=x, y=y, w=w, h=h, conf=conf, label=label)


def frames(n):
    for i in range(n):
        yield NS(frame_id=i + 1, bgr=np.zeros((90, 160, 3), np.uint8))


class Request:
    latency = 1.25

    def __init__(self, pool):
        self.pool = pool
        self.active = False
        self.data = np.zeros((1, 14, 8400), dtype=np.float32)

    def start_async(self, inputs, share_inputs):
        if self.active or not share_inputs:
            raise RuntimeError("Invalid request ownership")
        self.active = True
        self.slot = self.pool.submitted
        self.pool.submitted += 1
        self.data.fill(0)
        self.data[0, :4, 0] = .5, .5, .1, .1
        self.data[0, 7, 0] = .8 + self.slot * .001

    def wait_for(self, timeout):
        if self.pool.fail == self.slot:
            return False
        self.active = False
        return True

    def get_output_tensor(self):
        return self

    def cancel(self):
        self.pool.canceled += 1

    def wait(self):
        self.active = False


class Pool:
    def __init__(self, fail):
        self.submitted = self.canceled = 0
        self.fail = fail
        self.requests = []

    def input(self):
        return 0

    def create_infer_request(self):
        self.requests.append(Request(self))
        return self.requests[-1]


def detector(count=3, fail=None):
    result = aerial.OverheadDetector.__new__(aerial.OverheadDetector)
    result.compiled = Pool(fail)
    result.count = count
    return result


class OverheadPrecisionTests(unittest.TestCase):
    def test_full_hd_portrait_and_odd_views_cover_every_pixel(self):
        self.assertEqual(aerial.tile_windows(1920, 1080), [(0, 0, 1080, 1080), (840, 0, 1920, 1080)])
        self.assertEqual(aerial.tile_windows(1080, 1920), [(0, 0, 1080, 1080), (0, 840, 1080, 1920)])
        for w, h, count in ((501, 501, 4), (641, 479, 4), (1201, 253, 2), (315, 881, 2)):
            mask = np.zeros((h, w), np.uint8)
            windows = aerial.tile_windows(w, h)
            self.assertEqual(len(windows), count)
            for x, y, right, bottom in windows:
                mask[y:bottom, x:right] += 1
            self.assertGreaterEqual(mask.min(), 1)
            self.assertGreaterEqual(mask.max(), 2)

    def test_tile_edges_restore_global_coordinates_and_reject_artifacts(self):
        _, left, right = aerial._views(frames(1))
        detections = [
            box(0), box(5, conf=.449), box(19, label="person"), box(30, label="bicycle"),
            box(42, label="motorcycle", conf=.45), box(80, label="bus"),
        ]
        kept = list(aerial._candidates(right, detections))
        self.assertEqual([(b.label, b.x) for b in kept], [("motorcycle", 112), ("bus", 150)])
        self.assertEqual(detections[4].x, 42)
        self.assertEqual(list(aerial._candidates(left, detections)), [detections[0], detections[4]])
        square = NS(frame_id=1, bgr=np.zeros((100, 100, 3), np.uint8))
        last = list(aerial._views([square]))[-1]
        kept = list(aerial._candidates(last, [box(10, y=0), box(10, y=30)]))
        self.assertEqual([(b.x, b.y) for b in kept], [(53, 73)])

    def test_duplicate_suppression_keeps_original_boxes_order_and_neighbors(self):
        base = [box(10, conf=.37), box(40, label="person")]
        extra = [
            box(11, conf=.99, label="truck"), box(11, y=31, w=5, h=6),
            box(22, conf=.75), box(23, conf=.9, label="bus"), box(40, conf=.5),
        ]
        merged = aerial.merge_vehicles(base, extra)
        self.assertEqual(merged, [*base, extra[3], extra[4]])
        self.assertEqual(len(base), 2)
        self.assertEqual(len(aerial.merge_vehicles([box(1)] * 300, extra)), 300)

    def test_requests_preserve_order_detach_results_and_account_for_every_view(self):
        for n in (1, 2, 3):
            with self.subTest(requests=n):
                model = detector(n)
                telemetry = dict(decode_wait_ms=0.)
                captured = list(frames(5))
                results = list(model.ordered(iter(captured), telemetry, precision=True))
                self.assertEqual(len(results), len(captured))
                for i, (frame, prediction) in enumerate(results):
                    self.assertIs(frame, captured[i])
                    boxes = prediction._predict({"frame": i + 1}).detections
                    self.assertEqual(len(boxes), 3)
                    self.assertAlmostEqual(boxes[0].conf, .8 + i * .003, places=5)
                    self.assertEqual(prediction.stages_ms["forward"], 3 * Request.latency)
                self.assertEqual(telemetry["overhead_base_vehicles"], 5)
                self.assertEqual(telemetry["overhead_tile_passes"], 10)
                self.assertEqual(telemetry["overhead_tile_candidates"], 10)
                self.assertEqual(telemetry["overhead_tile_added"], 10)
                self.assertEqual(len(model.compiled.requests), n)
                self.assertTrue(all(not r.active for r in model.compiled.requests))

    def test_default_keeps_single_pass_and_existing_telemetry(self):
        model = detector()
        telemetry = dict(decode_wait_ms=0.)
        results = list(model.ordered(frames(3), telemetry))
        self.assertEqual(model.compiled.submitted, 3)
        self.assertEqual([len(p.detected.detections) for _, p in results], [1, 1, 1])
        self.assertEqual(set(telemetry), {"decode_wait_ms"})

    def test_refill_precedes_decode_without_overwriting_detached_scores(self):
        for capacity in (1, 2, 3):
            with self.subTest(capacity=capacity):
                model = detector(capacity)
                observed = []
                decode = aerial.decode

                def check(output, geometry):
                    observed.append(model.compiled.submitted)
                    return decode(output, geometry)

                with patch.object(aerial, "decode", side_effect=check):
                    results = list(model.ordered(frames(6), dict(decode_wait_ms=0.)))
                self.assertEqual(observed, [min(6, i + 1 + capacity) for i in range(6)])
                for i, (frame, pred) in enumerate(results):
                    self.assertEqual(frame.frame_id, i + 1)
                    self.assertAlmostEqual(pred.detected.detections[0].conf, .8 + .001 * i)
                self.assertTrue(all(not r.active for r in model.compiled.requests))

    def test_decode_failure_cancels_every_resubmitted_request(self):
        model = detector(3)
        with patch.object(aerial, "decode", side_effect=ValueError("Bad output")):
            with self.assertRaisesRegex(ValueError, "Bad output"):
                next(model.ordered(frames(6), dict(decode_wait_ms=0.)))
        self.assertEqual(model.compiled.submitted, 4)
        self.assertEqual(model.compiled.canceled, 3)
        self.assertTrue(all(not r.active for r in model.compiled.requests))

    def test_timeout_aborts_partial_frame_and_early_close_drains_requests(self):
        for fail in (None, 1):
            model = detector(fail=fail)
            stream = model.ordered(frames(6), dict(decode_wait_ms=0.), precision=True)
            if fail is None:
                next(stream)
                stream.close()
            else:
                with self.assertRaises(TimeoutError):
                    next(stream)
            self.assertGreater(model.compiled.canceled, 0)
            self.assertTrue(all(not r.active for r in model.compiled.requests))

    def test_worker_routes_precision_and_rejects_mixed_checkpoint(self):
        f = fixture.FieldWorkerTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.addCleanup(f.tearDown)
        f.engine.provenance = {"detector_sha256": "a" * 64}
        modes = []

        class Detector:
            def ordered(self, source, telemetry, *, precision=False):
                modes.append(precision)
                for item in source:
                    yield item, f.engine.detector

        with patch.object(aerial, "OverheadDetector", return_value=Detector()):
            first = f.engine.process(f.request(scene_profile="overhead_precision", checkpoint_enabled=True))
            self.assertEqual(first["profile"]["scene_profile"], "overhead_precision")
            self.assertEqual(first["checkpoint"]["provenance"]["detector_sha256"], aerial.DIGEST)
            normal = f.engine.process(f.request(camera="cam02", scene_profile="overhead"))
            self.assertEqual(normal["profile"]["scene_profile"], "overhead")
            self.assertEqual(modes, [True, False])
            with self.assertRaises(ValueError):
                f.engine.process(f.request(seq=1, scene_profile="overhead", checkpoint_enabled=True,
                                           restore_checkpoint=first["checkpoint"]))
