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
            first = backend(torch.full((1, 3, 640, 640), .25))[0]
            second = backend(torch.full((1, 3, 640, 640), 1.5))[0]
            self.assertGreaterEqual(detector._model.predictor.stages_ms['forward'],0)
            self.assertTrue(torch.allclose(first, torch.full_like(first, .25), atol=1e-5))
            self.assertTrue(torch.allclose(second, torch.full_like(second, 1.5), atol=1e-5))
            with self.assertRaisesRegex(RuntimeError, "float32 CPU tensor"):
                backend(torch.zeros((1, 3, 640, 640), dtype=torch.float64))
