"""Tiny synthetic MP4 stand-ins. Real frame reader, motion tracker, line logic and votes."""

from contextlib import nullcontext, redirect_stderr
from fractions import Fraction
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
import worker
from test_async_inference import FakeDetector
from vision import field_worker


class Container:
    streams = SimpleNamespace(video=[SimpleNamespace()])

    def __init__(self, stream):
        self.data = stream.read()

    def decode(self, stream):
        for index, pixel in enumerate(self.data):
            yield SimpleNamespace(
                pts=102 + index,
                time_base=Fraction(1, 25),
                to_ndarray=lambda format, v=pixel: np.full((24, 32, 3), v, np.uint8),
            )


def analyze(frame, detector, tracker, ids, session):
    bottom = 0.449 + frame.frame_id * 0.008
    rows = (
        []
        if not frame.bgr[0, 0, 0]
        else [dict(label="car", confidence=0.94, box=[0.3, bottom - 0.2, 0.6, bottom])]
    )
    result = tracker.update(rows, frame.frame_id, frame.timestamp, ids)
    objects = [dict(row, observed=True, track_id=f"{session}:{row['track_id']}") for row in result["objects"]]
    return SimpleNamespace(
        metadata=dict(
            session_id=session,
            frame_id=frame.frame_id,
            objects=objects,
            tracking=dict(ended_ids=[f"{session}:{key}" for key in result["ended_ids"]]),
        )
    )


class FakeCuda:
    def __init__(self):
        self.transactions = []
        self.closed = False
        self.fail_once = False

    def predict(self, frame):
        self.transactions.append((frame.frame_id, frame.epoch, frame.elapsed_us, threading.current_thread()))
        if self.fail_once:
            self.fail_once = False
            raise RuntimeError("GPU unavailable")
        label = "Sedan" if frame.pixels[0] == 1 else "Van"
        return [(label, 0.99, box) for _, box in frame.objects.values()]

    def close(self):
        self.closed = True


class FieldWorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.gpu = FakeCuda()
        self.engine = field_worker.FieldEngine(
            FakeDetector(),
            self.gpu,
            SimpleNamespace(LatestFrameReader=worker.LatestFrameReader, analyze_frame=analyze),
            SimpleNamespace(open=lambda stream, **kw: nullcontext(Container(stream))),
        )

    def tearDown(self):
        self.engine.close()
        self.assertTrue(self.gpu.closed)
        self.assertFalse(any(thread.is_alive() for *_, thread in self.gpu.transactions))

    def request(self, camera="cam01", seq=0, pixel=1, length=10, **extra):
        path = self.tmp / f"{camera}-{seq}.mp4"
        data = bytes([pixel] * length)
        path.write_bytes(data)
        return (
            dict(
                camera_id=camera,
                path=str(path),
                epoch="first",
                sequence=seq,
                duration_seconds=length / 25,
                line=[0, 0.5, 1, 0.5],
                sha256=sha256(data).hexdigest(),
            )
            | extra
        )

    def test_alternating_cameras_late_votes_and_one_shared_inference_child(self):
        a0 = self.engine.process(self.request())
        self.assertEqual(a0["profile"], dict(batch_size=1, requests=3, crossing_review=False, compact_prepare=True))
        self.assertEqual(len(self.engine.detector.compiled.requests), 3)
        b0 = self.engine.process(self.request("cam02", pixel=2, line=None))
        a1 = self.engine.process(self.request(seq=1))
        b1 = self.engine.process(self.request("cam02", seq=1, pixel=2, line=None))
        self.assertNotEqual(a0["session_id"], b0["session_id"])
        self.assertEqual(a0["session_id"], a1["session_id"])
        self.assertEqual(b0["session_id"], b1["session_id"])
        self.assertEqual((a0["frames"], a1["frames"], a1["session_frames"]), (10, 10, 20))
        self.assertEqual([r["uvh_samples"] for r in (a0, b0, a1, b1)], [4, 4, 4, 4])
        self.assertEqual([r["tracks"] for r in (a0, b0, a1, b1)], [1, 1, 1, 1])
        self.assertEqual(a0["counts"]["UNKNOWN"], 1)
        self.assertEqual((a1["counts"]["LV"], b1["counts"]["MV"]), (1, 1))
        self.assertEqual(a1["tracks_detail"][0]["itc_auto"], "CAR")
        self.assertEqual(a1["tracks_detail"][0]["native_label"], "Sedan")
        self.assertGreaterEqual(json.loads(a1["tracks_detail"][0]["native_votes"])["Sedan"], 3)
        self.assertEqual(b1["tracks_detail"][0]["itc_auto"], "UNKNOWN")
        self.assertEqual(b1["tracks_detail"][0]["native_label"], "Van")
        self.assertEqual(b1["tracks_detail"][0]["itc_reason"], "weight_check_needed")
        self.assertEqual((a0["crossings"], a1["crossings"], b1["crossings"]), (1, 1, None))
        self.assertEqual((a0["crossing_counts"]["UNKNOWN"], a1["crossing_counts"]["LV"]), (1, 1))
        self.assertEqual(a0["events"][0]["direction"], "negative_to_positive")
        self.assertEqual(a1["events"], [])
        self.assertEqual(a1["tracks_detail"][0]["track_id"], 1)
        self.assertEqual(a1["tracks_detail"][0]["last_frame"], 20)
        self.assertEqual([row[0] for row in self.gpu.transactions], list(range(1, 17)))
        self.assertEqual(len({row[-1] for row in self.gpu.transactions}), 1)
        self.assertNotIn(threading.current_thread(), {row[-1] for row in self.gpu.transactions})

    def test_twenty_two_independent_cameras_and_continuous_native_timestamps(self):
        ids = [f"cam{i:02d}" for i in range(1, 23)]
        first = [self.engine.process(self.request(cid, length=6)) for cid in ids]
        self.assertEqual(len({r["session_id"] for r in first}), 22)
        for i in reversed(range(len(ids))):
            result = self.engine.process(self.request(ids[i], seq=1, length=14))
            self.assertEqual(result["session_id"], first[i]["session_id"])
            self.assertEqual(result["counts"]["LV"], 1)
            self.assertEqual(result["crossings"], 1)
            self.assertEqual(result["events"][0]["frame_before"], 6)
            self.assertEqual(result["events"][0]["frame_after"], 7)
            self.assertEqual(result["events"][0]["elapsed_us"], 215000)
        with self.assertRaisesRegex(ValueError, "capacity"):
            self.engine.process(self.request("cam23"))
        self.assertEqual(set(self.engine.cameras), set(ids))

    def test_gap_new_epoch_and_geometry_do_not_bridge_tracks(self):
        requests = [
            self.request(seq=0),
            self.request(seq=3),
            self.request(seq=4, epoch="next"),
            self.request(seq=5, epoch="next", line=None),
        ]
        results = [self.engine.process(request) for request in requests]
        self.assertEqual(len({r["session_id"] for r in results}), len(requests))
        self.assertTrue(all(r["session_frames"] == 10 for r in results))
        self.assertTrue(all(r["counts"]["UNKNOWN"] == 1 for r in results))

    def test_split_and_contiguous_media_have_identical_votes_and_crossings(self):
        whole = self.engine.process(self.request(length=30))
        split = [
            self.engine.process(self.request("cam02", seq=i, length=size))
            for i, size in enumerate((6, 3, 5, 16))
        ]
        for key in ("tracks", "counts", "crossing_counts", "session_frames", "tracks_detail"):
            self.assertEqual(whole[key], split[-1][key])
        self.assertEqual(whole["uvh_samples"], sum(part["uvh_samples"] for part in split))

        # A previously emitted event can have been unresolved when published.
        def identity(row):
            return (row["track_id"], row["crossing_index"], row["direction"], row["elapsed_us"])

        self.assertEqual(
            [identity(e) for e in whole["events"]], [identity(e) for part in split for e in part["events"]]
        )

    def test_model_verification_preserves_timestamped_bytes_and_rejects_graph_changes(self):
        import onnx
        from vision.onnx_artifact import stable_bytes

        def model(date, operation):
            x, y = [onnx.helper.make_tensor_value_info(name, onnx.TensorProto.FLOAT, [1]) for name in "xy"]
            node = onnx.helper.make_node(operation, ["x"], ["y"])
            value = onnx.helper.make_model(onnx.helper.make_graph([node], "test", [x], [y]))
            onnx.helper.set_model_props(value, {"date": date})
            return value

        target = self.tmp / "models/weights/yolov8n.onnx"
        target.parent.mkdir(parents=True)
        original = model("old", "Identity").SerializeToString()
        target.write_bytes(original)
        (self.tmp / "models/active-model.json").write_text(
            json.dumps(
                dict(
                    weights="models/weights/yolov8n.onnx",
                    weights_sha256=sha256(stable_bytes(model("new", "Identity"))).hexdigest(),
                )
            )
        )
        self.assertEqual(field_worker.detector_weights(self.tmp), target)
        self.assertEqual(target.read_bytes(), original)
        target.write_bytes(model("old", "Neg").SerializeToString())
        with self.assertRaisesRegex(ValueError, "detector mismatch"):
            field_worker.detector_weights(self.tmp)

    def test_field_detector_uses_only_published_builds_for_the_active_profile(self):
        import onnx
        from vision.onnx_artifact import stable_bytes

        target = self.tmp / "models/weights/yolov8n.onnx"
        target.parent.mkdir(parents=True)
        x, y = [onnx.helper.make_tensor_value_info(name, onnx.TensorProto.FLOAT, [1]) for name in "xy"]
        graph = onnx.helper.make_graph([onnx.helper.make_node("Identity", ["x"], ["y"])], "test", [x], [y])
        model = onnx.helper.make_model(graph)
        onnx.helper.set_model_props(model, {"date": "original"})
        target.write_bytes(model.SerializeToString())
        actual = sha256(stable_bytes(model)).hexdigest()
        profile = dict(weights="models/weights/yolov8n.onnx", weights_sha256="a" * 64,
                       manifest="models/model-manifest.json")
        (self.tmp / "models/active-model.json").write_text(json.dumps(profile))
        reference = dict(file="weights/yolov8n.onnx", sha256="a" * 64, source_sha256="b" * 64,
                         additional_builds=[dict(sha256=actual)])
        published = dict(sha256="b" * 64, onnx_export=reference)
        manifest = self.tmp / profile["manifest"]
        manifest.write_text(json.dumps(published))
        self.assertEqual(field_worker.verified_detector(self.tmp), (target, actual))
        for wrong in (dict(sha256="0" * 64), dict(file="other.onnx"), dict(source_sha256="c" * 64)):
            manifest.write_text(json.dumps(dict(published, onnx_export={**reference, **wrong})))
            with self.assertRaisesRegex(ValueError, "manifest mismatch"):
                field_worker.verified_detector(self.tmp)
        (self.tmp / ".toolchain").mkdir(exist_ok=True)
        (self.tmp / ".toolchain/local-model-manifest.json").write_text(json.dumps(published))
        reference["additional_builds"] = []
        manifest.write_text(json.dumps(published))
        with self.assertRaisesRegex(ValueError, "detector mismatch"):
            field_worker.verified_detector(self.tmp)

    def test_failure_discards_only_affected_camera_and_fails_closed(self):
        a = self.engine.process(self.request())
        b = self.engine.process(self.request("cam02"))
        self.gpu.fail_once = True
        with self.assertRaisesRegex(RuntimeError, "GPU unavailable"):
            self.engine.process(self.request(seq=1))
        self.assertNotEqual(a["session_id"], self.engine.process(self.request(seq=1))["session_id"])
        self.assertEqual(b["session_id"], self.engine.process(self.request("cam02", seq=1))["session_id"])
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            self.engine.process(self.request(seq=2, sha256="0" * 64))
        self.assertNotIn("cam01", self.engine.cameras)

    def test_no_motor_frames_no_inference_and_retired_track_storage_is_bounded(self):
        first = self.engine.process(self.request(length=20))
        empty = self.engine.process(self.request(seq=1, pixel=0, length=60))
        self.assertEqual(empty["counts"], first["counts"])
        self.assertEqual(empty["uvh_samples"], 0)
        ctx = self.engine.cameras["cam01"]
        self.assertEqual((ctx.active, ctx.sides, ctx.votes.tracks), ({}, {}, {}))

    def test_protocol_rejects_network_paths_and_invalid_lines_then_recovers(self):
        stream, output = StringIO(), StringIO()
        for path in ("rtsp://example.invalid/main", "//example.invalid/video.mp4", "relative.mp4"):
            stream.write(json.dumps(self.request(path=path)) + "\n")
        stream.write(json.dumps(self.request(line=[0.1, 0.1, 0.1, 0.1])) + "\n")
        stream.write(json.dumps(self.request()) + "\n")
        stream.seek(0)
        with redirect_stderr(StringIO()):
            field_worker.serve(self.engine, stream, output)
        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(rows[0], {"ready": True})
        self.assertEqual(len(rows), 6)
        self.assertTrue(all("error" in row for row in rows[1:5]))
        self.assertEqual(rows[-1]["tracks"], 1)

    def test_large_source_preserves_bgr_order_and_full_view(self):
        pixels = np.full((32, 64, 3), [5, 31, 97], np.uint8)
        pixels[:, 32:] = [17, 53, 128]
        with patch.object(field_worker, "MAX_FRAME_BYTES", 1):
            data, height, width = field_worker._pixels(pixels)
        image = np.frombuffer(data, np.uint8).reshape(height, width, 3)
        self.assertEqual((height, width), (640, 640))
        self.assertEqual(image[0, 0].tolist(), [5, 31, 97])
        self.assertEqual(image[-1, -1].tolist(), [17, 53, 128])


if __name__ == "__main__":
    unittest.main()
