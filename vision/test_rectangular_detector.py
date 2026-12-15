"""Opt-in CPU detector shape, coordinate and profile tests."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from worker import WorkerError, build_parser, run_worker


ROOT = Path(__file__).resolve().parents[1]
CANDIDATE = ROOT / 'models/weights/candidates/yolov8n-384x640.onnx'
CLIP = ROOT / 'output/vision/road-traffic-demo/road-traffic-demo-first-90-seconds.mp4'


class RectangularWorkerTests(unittest.TestCase):
    def test_cli_does_not_change_default(self):
        args = ['--simulate-live', __file__, '--session-id', 'test']
        self.assertIsNone(build_parser().parse_args(args).input_height)
        parsed = build_parser().parse_args(args + ['--input-height', '384'])
        self.assertEqual((parsed.input_height, parsed.input_size), (384, 640))

    def test_incompatible_modes_are_rejected_before_inference(self):
        settings = dict(source=__file__, weights=Path('unused'), session_id='test', max_fps=25,
                        max_frames=1, input_height=384, offline=False, simulate_live=True, engine='openvino')
        for change in (dict(engine='onnxruntime'), dict(input_size=1280), dict(input_height=640),
                       dict(input_height=384.0), dict(tracker_type='iou'), dict(device='cuda'),
                       dict(detection_profile='accuracy'), dict(pipelined_output=True),
                       dict(offline=True, simulate_live=False)):
            with self.subTest(change=change), self.assertRaisesRegex(WorkerError, '384 x 640'):
                run_worker(**(settings | change))


@unittest.skipUnless(importlib.util.find_spec('openvino'), 'optional OpenVINO environment')
class RectangularInferenceTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.enterContext(patch.dict(os.environ, YOLO_CONFIG_DIR=directory.name, YOLO_AUTOINSTALL='false',
                                     CUDA_VISIBLE_DEVICES=''))

    def build(self, *, height=384, metadata='[384, 640]', anchors=5040, car='car'):
        import numpy as np
        import onnx
        from onnx import TensorProto, helper, numpy_helper
        from openvino_runtime import configure_openvino_cpu

        # Synthetic detections in model coordinates. The second one extends
        # beyond the lower and right edges of the source.
        raw = np.zeros((1, 84, anchors), dtype=np.float32)
        raw[0, :4, 0], raw[0, 6, 0] = [248, 72, 120, 60], .98
        raw[0, :4, 1], raw[0, 9, 1] = [630, 370, 40, 40], .95
        graph = helper.make_graph(
            [helper.make_node('Identity', ['raw'], ['output0'])], 'rectangular',
            [helper.make_tensor_value_info('images', TensorProto.FLOAT, [1, 3, height, 640])],
            [helper.make_tensor_value_info('output0', TensorProto.FLOAT, list(raw.shape))],
            [numpy_helper.from_array(raw, name='raw')])
        model = helper.make_model(graph, opset_imports=[helper.make_opsetid('', 12)])
        names = {i: str(i) for i in range(80)}
        names.update({0: 'person', 1: 'bicycle', 2: car, 3: 'motorcycle', 5: 'bus', 7: 'truck'})
        helper.set_model_props(model, {'stride': '32', 'imgsz': metadata, 'names': repr(names)})
        weights = self.directory / 'geometry.onnx'
        onnx.save(model, str(weights))
        detector = SimpleNamespace(_model=SimpleNamespace(predictor=None))
        configure_openvino_cpu(detector, weights, threads=1, input_height=384)
        return detector._model.predictor

    def test_invalid_dimensions_output_or_road_class_names(self):
        for change in (dict(height=640), dict(metadata='[640, 384]'), dict(anchors=8400), dict(car='bus')):
            with self.subTest(change=change), self.assertRaisesRegex(RuntimeError, 'input size|COCO'):
                self.build(**change)

    def test_letterbox_reversal_and_edge_clipping_after_scalar_imgsz_reset(self):
        import numpy as np
        import torch
        predictor = self.build()
        predictor.args.save = False
        for source, expected in [((360, 640), [188, 30, 308, 90]),
                                 ((720, 1280), [376, 60, 616, 180]),
                                 ((640, 640), [100, 70, 300, 170])]:
            with self.subTest(source=source):
                predictor.args.imgsz = 640
                result, = predictor(source=np.zeros((*source, 3), dtype=np.uint8))
                self.assertEqual(list(predictor.imgsz), [384, 640])
                self.assertEqual(result.boxes.cls.tolist(), [2, 5])
                np.testing.assert_allclose(result.boxes.xyxy[0].numpy(), expected, atol=.01)
                if source == (360, 640):
                    np.testing.assert_allclose(result.boxes.xyxy[1].numpy(), [610, 338, 640, 360], atol=.01)
        with self.assertRaisesRegex(RuntimeError, 'static input tensor'):
            predictor.model(torch.zeros((1, 3, 640, 640)))

    @unittest.skipUnless(CANDIDATE.is_file() and CLIP.is_file(), 'optional local candidate and demo clip')
    def test_real_model_uses_hashed_rectangular_profile_without_uvh(self):
        rows = []
        result = run_worker(str(CLIP), weights=CANDIDATE, session_id='test-rect', max_fps=30,
                            max_frames=2, cpu_threads=1, engine='openvino', input_height=384,
                            offline=False, simulate_live=True, emit=rows.append)
        self.assertEqual(result, 0)
        profile = dict(rows[0]['live_tracking_profile'])
        sha = profile.pop('policy_sha256')
        self.assertEqual((profile['input_height'], profile['input_size']), (384, 640))
        self.assertEqual(sha, hashlib.sha256(json.dumps(profile, sort_keys=True, separators=(',', ':')).encode()).hexdigest())
        frames = [r for r in rows if r['type'] == 'frame']
        self.assertEqual(len(frames), 2)
        for frame in frames:
            self.assertTrue(frame['objects'])
            for obj in frame['objects']:
                x1, y1, x2, y2 = obj['box']
                self.assertTrue(0 <= x1 < x2 <= 1 and 0 <= y1 < y2 <= 1)
