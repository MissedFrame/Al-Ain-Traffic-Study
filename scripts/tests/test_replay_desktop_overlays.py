"""Synthetic replay contract checks. CPU-only and no archived media or weights needed."""

from collections import deque
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch
from uuid import uuid4


SCRIPTS = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    app = NS(**runpy.run_path(str(SCRIPTS / "replay-desktop-overlays.py")))
    import overlay_detection_cache as cache
    from vision.field_geometry import FrameGeometry


def evidence(index, epoch, session):
    geometry = FrameGeometry(index * 2 + 1)
    box = [0.012345, 0.22, 0.5, 0.667891]
    geometry.append(index * 95000, [(31, box)])
    geometry.append(index * 95000 + 41000, [(31, box)])
    result = dict(
        profile=dict(requests=3), frames=2, session_frames=2 * index + 2, session_id=session,
        tracks=1, crossings=1, detector_sha256="a" * 64,
        events=[] if index else [dict(track_id=31, elapsed_us=19724, study_class="LV")],
        tracks_detail=[dict(track_id=31, first_frame=1, last_frame=2 * index + 2, last_box=box,
                            label="car", crossings=1, study_class="LV")],
    )
    return dict(camera="cam01", epoch=epoch, seq=index, line="null", seconds=.095,
                sha=sha256(b"video").hexdigest(), result=result), geometry.export()["frame_geometry"]


class ArchiveReplayTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.source = self.home / "source.mp4"
        self.source.write_bytes(b"video")
        epoch, session = str(uuid4()), str(uuid4())
        self.rows, self.payloads = zip(*(evidence(i, epoch, session) for i in range(2)))
        self.enterContext(patch.dict(app.complete.__globals__, {"source": lambda home, row: self.source}))

    def test_classes_can_differ_but_ids_events_labels_and_geometry_must_match(self):
        saved = self.rows[0]["result"]
        actual = deepcopy(saved)
        actual["events"][0]["study_class"] = "UNKNOWN"
        actual["tracks_detail"][0]["study_class"] = "UNKNOWN"
        app.parity(saved, actual)
        for key, value in (("label", "truck"), ("track_id", 9), ("first_frame", 2), ("last_frame", 5),
                           ("last_box", [0., 0., .2, .2]), ("crossings", 2)):
            changed = deepcopy(actual)
            changed["tracks_detail"][0][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                app.parity(saved, changed)
        del saved["tracks_detail"][0]["last_box"]
        app.parity(saved, actual)
        actual["events"][0]["elapsed_us"] += 1
        with self.assertRaises(ValueError):
            app.parity(saved, actual)

    def test_exact_session_geometry_and_timestamps_including_gaps(self):
        app.verify_geometry(self.rows, self.payloads)
        for time, track, left in ((95001, 31, .012345), (95000, 7, .012345), (95000, 31, .012346)):
            changed = FrameGeometry(3)
            for t in (time, time + 41000):
                changed.append(t, [(track, (left, .22, .5, .667891))])
            with self.assertRaises((ValueError, KeyError)):
                app.verify_geometry(self.rows, [self.payloads[0], changed.export()["frame_geometry"]])
        self.rows[1]["result"]["session_frames"] += 1
        with self.assertRaisesRegex(ValueError, "Incomplete session"):
            app.rebuild(self.home, self.rows, app.Detector())
        self.assertFalse((self.home / "overlays").exists())

    def test_failed_cached_verification_retries_once_and_cannot_publish_bad_geometry(self):
        detector = app.Detector(frame_cache=True)
        outputs = [{**r["result"], "frame_geometry": g} for r, g in zip(self.rows, self.payloads)]
        bad = deepcopy(outputs)
        bad[0]["frame_geometry"]["first_frame"] += 1
        with patch.object(app.Detector, "replay", autospec=True, side_effect=[bad, bad]) as attempt:
            with self.assertRaisesRegex(ValueError, "Geometry range mismatch"):
                app.rebuild(self.home, self.rows, detector)
            self.assertEqual(attempt.call_count, 2)
            self.assertIsNone(attempt.call_args.args[0].frames)
            self.assertFalse((self.home / "overlays").exists())
        with patch.object(app.Detector, "replay", autospec=True, side_effect=[bad, outputs]) as attempt:
            self.assertEqual(app.rebuild(self.home, self.rows, detector), 4)
            self.assertEqual(attempt.call_count, 2)
            self.assertTrue(app.complete(self.home, self.rows))

    def test_publishing_is_exclusive_and_skip_requires_valid_envelope_and_media(self):
        self.assertFalse(app.complete(self.home, self.rows))
        for row, data in zip(self.rows, self.payloads):
            path = app.target(self.home, row)
            item = app.envelope(row, data)
            app.publish(path, item)
            app.publish(path, item)
            with self.assertRaisesRegex(ValueError, "already present"):
                app.publish(path, {**item, "sha": "b" * 64})
            self.assertEqual(app.read(path), item)
        self.assertEqual(app.rebuild(self.home, self.rows, app.Detector(), skip_complete=True), 0)
        self.source.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "source changed"):
            app.complete(self.home, self.rows)
        self.source.write_bytes(b"video")
        self.rows[1]["result"]["session_id"] = str(uuid4())
        with self.assertRaisesRegex(ValueError, "identity"):
            app.complete(self.home, self.rows)

    def test_reject_unsafe_camera_epoch_or_sequence(self):
        for bad in (dict(camera="cam01/.."), dict(epoch="../archive"), dict(seq=-1), dict(seq=True)):
            with self.assertRaises(ValueError):
                app.target(self.home, {**self.rows[0], **bad})

    def test_session_cache_separates_detector_tracking_source_and_timing(self):
        original = app.cache_key(self.rows)
        for scene in ("parallel_precision", "dense_precision", "hsr_precision", "coverage"):
            others = deepcopy(self.rows)
            for row in others:
                row["result"]["profile"].update(scene_profile=scene, requests=2)
            self.assertEqual(app.cache_key(others), original)
        for scene in ("dense", "overhead", "overhead_precision"):
            others = deepcopy(self.rows)
            others[0]["result"]["profile"]["scene_profile"] = scene
            self.assertNotEqual(app.cache_key(others), original)
        for key, value in (("sha", "c" * 64), ("seconds", .1), ("line", "[0,.1,1,.1]")):
            others = deepcopy(self.rows)
            others[0][key] = value
            self.assertNotEqual(app.cache_key(others), original)
        profile = self.rows[0]["result"]["profile"]
        profile["requests"] = 1
        self.assertNotEqual(app.cache_key(self.rows), original)
        profile["detector_backend"] = "cuda"
        with self.assertRaises(ValueError):
            app.cache_key(self.rows)

    def test_cached_session_rechecks_target_evidence(self):
        engine = app.Detector()
        proof = [{**deepcopy(r["result"]), "frame_geometry": g} for r, g in zip(self.rows, self.payloads)]
        with patch.object(engine, "replay", return_value=proof) as replay:
            engine.checked_session(self.home, self.rows)
            engine.checked_session(self.home, self.rows)
            self.assertEqual(replay.call_count, 1)
            self.assertEqual(engine.reused, 4)
            self.rows[1]["result"]["tracks_detail"][0]["label"] = "bus"
            with self.assertRaisesRegex(ValueError, "label"):
                engine.checked_session(self.home, self.rows)


class Predictor:
    def _predict(self, frame):
        n = frame["data"][0]
        return NS(detections=[NS(label="car", conf=.8, x=n, y=2, w=3, h=5)] if n else [])


class Pipeline:
    def __init__(self, detector, requests, *, field_mode):
        self.detector = detector
        self.limit = requests
        self.queue = deque()

    @property
    def full(self):
        return len(self.queue) == self.limit

    def submit(self, frame):
        if self.full:
            raise RuntimeError("Exceeded request limit")
        self.queue.append(frame)

    def collect(self):
        return self.queue.popleft()

    def postprocess(self, frame):
        return NS(captured=frame, detected=self.detector._predict(dict(data=frame.bgr)))

    def close(self):
        self.queue.clear()


class DetectionCacheTests(unittest.TestCase):
    def frames(self, sequence):
        for n, value in enumerate(sequence):
            yield NS(frame_id=n + 1, timestamp=n, bgr=bytes([value]))

    @patch.object(cache, "OpenVinoRequests", Pipeline)
    def test_order_across_async_misses_and_long_hit_streaks(self):
        for requests in (1, 2, 3):
            memo = cache.FrameCache()
            sequence = [0, 1, 2, 3, 4, 1, 0, 5] + [1] * 40 + [6, 7, 8, 0, 8]
            for model in ("A", "A", "B"):
                before = memo.misses
                stream = memo.ordered(self.frames(sequence), Predictor(), requests, {}, model=model)
                observed = []
                for expected, (frame, results) in enumerate(stream, 1):
                    self.assertEqual(frame.frame_id, expected)
                    boxes = results._predict({"frame": expected}).detections
                    observed.append(int(boxes[0].x) if boxes else 0)
                self.assertEqual(observed, sequence)
                if model == "A" and before:
                    self.assertEqual(memo.misses, before)
                else:
                    self.assertGreaterEqual(memo.misses - before, 9)

    def test_shape_and_format_affect_key_and_hook_restores_on_failure(self):
        raw = memoryview(bytes([1, 2, 3, 4]))
        self.assertNotEqual(cache.image_key("A", raw), cache.image_key("A", raw.cast("B", (2, 2))))
        self.assertNotEqual(cache.image_key("A", raw), cache.image_key("A", raw.cast("H")))
        memo = cache.FrameCache(max_frames=2, max_boxes=1)
        list(memo.ordered(self.frames([1, 2, 3]), Predictor(), 1, {}, model="A"))
        self.assertEqual(len(memo.items), 1)
        original = object()
        worker = NS(ordered_detections=original)
        with self.assertRaises(RuntimeError):
            with memo.stream(worker, "A"):
                self.assertIsNot(worker.ordered_detections, original)
                raise RuntimeError("interrupt")
        self.assertIs(worker.ordered_detections, original)
