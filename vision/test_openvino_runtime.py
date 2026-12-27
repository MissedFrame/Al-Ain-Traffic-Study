"""Real CPU inference checks using a generated graph, without camera or weights."""
import importlib.util
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch


@unittest.skipUnless(importlib.util.find_spec("openvino"), "optional OpenVINO environment")
class OpenVinoRuntimeTests(unittest.TestCase):
    def test_full_hd_center_selection_matches_linear_resize_without_sharing_memory(self):
        import cv2
        import numpy as np
        from openvino_runtime import full_hd_input, rgb_input

        # Non-contiguous, flipped and offset sources exercise actual frame strides.
        buffer = np.random.default_rng(2203).integers(0, 256, (1080, 1924, 3), dtype=np.uint8)
        for image in (buffer[:, :1920], buffer[::-1, 3:1923, ::-1]):
            resized = cv2.resize(image, (640, 360), interpolation=cv2.INTER_LINEAR)
            expected = rgb_input(cv2.copyMakeBorder(resized, 140, 140, 0, 0, cv2.BORDER_CONSTANT, value=(114,)*3))
            actual = full_hd_input(image)
            self.assertTrue(np.array_equal(expected, actual))
            self.assertTrue(actual.flags.c_contiguous)
            self.assertFalse(np.shares_memory(actual, full_hd_input(image)))
        with self.assertRaises(ValueError):
            full_hd_input(buffer)

    def test_field_output_detaches_and_preserves_exact_nms_order_scores_and_boxes(self):
        import numpy as np
        import torch
        from openvino_runtime import _detach_field_output
        from ultralytics.utils.ops import non_max_suppression

        def nms(array):
            return non_max_suppression(torch.from_numpy(array), conf_thres=.25, iou_thres=.45)[0]

        rng = np.random.default_rng(131)
        for n in (0, 1, 6, 7, 150, 4500):
            with self.subTest(anchors=n):
                raw = np.zeros((1, 84, 8400), np.float32)
                raw[0, :4, :] = rng.uniform(10, 300, (4, 8400))
                raw[0, 4:, :] = .25  # exactly at the cutoff
                positions = rng.choice(8400, n, replace=False)
                raw[0, 5, positions] = np.nextafter(np.float32(.25), np.float32(.5))
                raw[0, 7, positions[::3]] = .9
                raw[0, 9, positions[1::3]] = .9
                detached = _detach_field_output(raw, .25)
                self.assertFalse(np.shares_memory(raw, detached))
                self.assertEqual(detached.shape[-1], 8400 if n in (6, 4500) else n)
                self.assertTrue(torch.equal(nms(raw.copy()), nms(detached)))
        for shape in [(1, 14, 8400), (1, 84, 6), (2, 84, 8400)]:
            other = np.zeros(shape, np.float32)
            result = _detach_field_output(other, .25)
            self.assertTrue(np.array_equal(result, other))
            self.assertFalse(np.shares_memory(result, other))

    def test_explicit_1280_export_runs_on_cpu_and_rejects_mismatched_size(self):
        import onnx
        import torch
        from onnx import TensorProto,helper
        from openvino_runtime import configure_openvino_cpu
        shape=[1,3,1280,1280]
        graph=helper.make_graph([helper.make_node('Identity',['images'],['output0'])],'high-resolution',
            [helper.make_tensor_value_info('images',TensorProto.FLOAT,shape)],
            [helper.make_tensor_value_info('output0',TensorProto.FLOAT,shape)])
        model=helper.make_model(graph,opset_imports=[helper.make_opsetid('',12)])
        helper.set_model_props(model,{'stride':'32','imgsz':'[1280, 1280]','names':"{0: 'car'}"})
        with TemporaryDirectory() as directory:
            weights=Path(directory)/'generated-1280.onnx';onnx.save(model,str(weights))
            detector=SimpleNamespace(_model=SimpleNamespace(predictor=None))
            with patch.dict(os.environ,{'YOLO_CONFIG_DIR':directory,'YOLO_AUTOINSTALL':'false','CUDA_VISIBLE_DEVICES':''}):
                runtime=configure_openvino_cpu(detector,weights,threads=2,input_size=1280)
                backend=detector._model.predictor.model
                output=backend(torch.full(shape,.25))[0]
                self.assertEqual(tuple(output.shape),tuple(shape))
                self.assertTrue(torch.allclose(output,torch.full(shape,.25)))
                self.assertEqual(runtime['execution_provider'],'OpenVINOCPU')
                with self.assertRaisesRegex(RuntimeError,'configured input size'):
                    configure_openvino_cpu(detector,weights,threads=2,input_size=640)

    def test_cpu_fp32_outputs_follow_input_and_do_not_alias_previous_result(self):
        import numpy as np
        import onnx
        from onnx import TensorProto, helper, numpy_helper
        import openvino as ov
        import torch
        from openvino_runtime import configure_openvino_cpu

        graph = helper.make_graph([
            helper.make_node("ReduceMean", ["images"], ["mean"], keepdims=0),
            helper.make_node("Expand", ["mean", "shape"], ["output0"]),
        ], "cpu-output-check",
            [helper.make_tensor_value_info("images", TensorProto.FLOAT, [1, 3, 640, 640])],
            [helper.make_tensor_value_info("output0", TensorProto.FLOAT, [1, 5, 4])],
            [numpy_helper.from_array(np.array([1, 5, 4], dtype=np.int64), name="shape")])
        model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 12)])
        helper.set_model_props(model, {"stride": "32", "imgsz": "[640, 640]", "names": "{0: 'car'}"})
        with TemporaryDirectory() as directory:
            weights = Path(directory) / "generated.onnx"
            onnx.save(model, str(weights))
            detector = SimpleNamespace(_model=SimpleNamespace(predictor=None))
            with patch.dict(os.environ, {"YOLO_CONFIG_DIR": directory, "YOLO_AUTOINSTALL": "false", "CUDA_VISIBLE_DEVICES": ""}):
                runtime = configure_openvino_cpu(detector, weights, threads=6, core_type='performance')
            backend = detector._model.predictor.model
            self.assertEqual(runtime["execution_provider"], "OpenVINOCPU")
            self.assertEqual(backend.compiled.get_property("EXECUTION_DEVICES"), ["CPU"])
            self.assertEqual(backend.compiled.get_property("INFERENCE_PRECISION_HINT"), ov.Type.f32)
            self.assertEqual(runtime['runtime_properties']['requested_threads'],6)
            self.assertEqual(runtime['runtime_properties']['effective_threads'],6)
            self.assertEqual(runtime['runtime_properties']['core_type'],'PCORE_ONLY')
            self.assertEqual(runtime['runtime_properties']['precision'],'FP32')
            predictor = detector._model.predictor
            predictor.imgsz = (640, 640)
            rng = np.random.default_rng(55)
            spare = predictor.prepare_field_input(np.zeros((1080, 1920, 3), dtype=np.uint8), None)
            for h, w in ((1080, 1920), (641, 397), (640, 640)):
                im = rng.integers(0, 256, size=(h, w, 3), dtype=np.uint8)
                expected = super(type(predictor), predictor).preprocess([im])
                actual = predictor.preprocess([im])
                self.assertTrue(actual.is_contiguous())
                self.assertTrue(torch.equal(actual, expected))
                recycled = predictor.prepare_field_input(im, spare)
                if h == 1080:
                    self.assertIs(recycled, spare)
                    self.assertTrue(torch.equal(recycled, expected))
                else:
                    self.assertIsNone(recycled)
            self.assertTrue(torch.equal(predictor.preprocess(actual), actual))
            first = backend(torch.full((1, 3, 640, 640), .25))[0]
            second = backend(torch.full((1, 3, 640, 640), 1.5))[0]
            self.assertGreaterEqual(detector._model.predictor.stages_ms['forward'],0)
            self.assertTrue(torch.allclose(first, torch.full_like(first, .25), atol=1e-5))
            self.assertTrue(torch.allclose(second, torch.full_like(second, 1.5), atol=1e-5))
            with self.assertRaisesRegex(RuntimeError, "float32 CPU tensor"):
                backend(torch.zeros((1, 3, 640, 640), dtype=torch.float64))
