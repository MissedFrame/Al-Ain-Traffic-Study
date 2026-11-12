"""Explicit CPU/FP32 OpenVINO adapter for the pinned OTVision predictor.

No AUTO device selection, GPU plugin selection, model conversion, quantization,
or downloads occur here. The same local ONNX model is compiled for CPU only.
"""
import ast
import time
from pathlib import Path

import numpy as np


def configure_openvino_cpu(detector, weights: Path, threads: int, input_size: int = 640, core_type: str = 'any',
                           inference_requests: int = 1):
    if type(inference_requests) is not int or inference_requests not in {1,3}:
        raise ValueError('Expected one or three CPU inference requests')
    if input_size not in {640,1280}:
        raise ValueError('Expected a validated static 640 or 1280 input size')
    if core_type not in {'any','performance'}:
        raise ValueError('Expected any or performance CPU core selection')
    import onnx
    import openvino as ov
    import torch
    from ultralytics.models.yolo.detect import DetectionPredictor

    class OpenVinoCpuBackend(torch.nn.Module):
        def __init__(self):
            super().__init__()
            model = onnx.load(str(weights), load_external_data=False)
            metadata = {item.key:item.value for item in model.metadata_props}
            self.names = ast.literal_eval(metadata['names'])
            self.stride = int(metadata['stride'])
            self.imgsz = ast.literal_eval(metadata['imgsz'])
            self.ch = 3
            self.device = torch.device('cpu')
            self.fp16 = self.pt = self.triton = self.dynamic = self.imx = self.end2end = False
            self.core = ov.Core()
            self.compiled = self.core.compile_model(str(weights), 'CPU', {
                'PERFORMANCE_HINT':'LATENCY' if inference_requests==1 else 'THROUGHPUT', 'INFERENCE_PRECISION_HINT':'f32',
                'INFERENCE_NUM_THREADS':threads,
                'SCHEDULING_CORE_TYPE':'PCORE_ONLY' if core_type == 'performance' else 'ANY_CORE',
            })
            devices = list(self.compiled.get_property('EXECUTION_DEVICES'))
            if not devices or any(not str(device).startswith('CPU') for device in devices):
                raise RuntimeError(f'OpenVINO did not select CPU exclusively: {devices}')
            if tuple(self.compiled.input().shape) != (1,3,input_size,input_size) or self.imgsz != [input_size,input_size]:
                raise RuntimeError('OpenVINO model input shape/metadata does not match the configured input size')
            if self.compiled.get_property('INFERENCE_PRECISION_HINT') != ov.Type.f32:
                raise RuntimeError('OpenVINO did not accept FP32 inference')
            self.request = self.compiled.create_infer_request()
            self.last_forward_ms = 0.0
            def property_value(name,convert):
                try:return convert(self.compiled.get_property(name))
                except (RuntimeError,TypeError,ValueError):return None
            self.runtime_properties = {
                'requested_threads':threads,
                'effective_threads':property_value('INFERENCE_NUM_THREADS',int),
                'core_type':property_value('SCHEDULING_CORE_TYPE',lambda value:str(value).rsplit('.',1)[-1]),
                'num_streams':property_value('NUM_STREAMS',int),
                'precision':'FP32',
            }
            if inference_requests!=1:
                self.runtime_properties['inference_requests']=inference_requests

        def forward(self, image, *args, **kwargs):
            if image.device.type != 'cpu' or image.dtype != torch.float32:
                raise RuntimeError('CPU OpenVINO input must be a float32 CPU tensor')
            started=time.perf_counter()
            self.request.infer({self.compiled.input():image.contiguous().numpy()}, share_inputs=True)
            # Give results their own storage: another inference must not modify
            # tensors retained by detector postprocessing or a previous result.
            result = [torch.from_numpy(np.array(self.request.get_output_tensor(index).data, copy=True))
                      for index in range(len(self.compiled.outputs))]
            self.last_forward_ms = (time.perf_counter()-started)*1000
            return result

        def warmup(self, imgsz=None):
            self(torch.zeros(imgsz or (1,3,input_size,input_size), dtype=torch.float32))

    class OpenVinoCpuPredictor(DetectionPredictor):
        def preprocess(self,*args,**kwargs):
            started=time.perf_counter()
            result=super().preprocess(*args,**kwargs)
            self.last_preprocess_ms=(time.perf_counter()-started)*1000
            return result

        def postprocess(self,*args,**kwargs):
            started=time.perf_counter()
            result=super().postprocess(*args,**kwargs)
            self.last_postprocess_ms=(time.perf_counter()-started)*1000
            return result

        @property
        def stages_ms(self):
            return {'preprocess':getattr(self,'last_preprocess_ms',0.0),
                    'forward':self.model.last_forward_ms,
                    'postprocess':getattr(self,'last_postprocess_ms',0.0)}

        def setup_model(self, model, verbose=True):
            self.model = OpenVinoCpuBackend()
            self.device = self.model.device
            self.args.half = False
            self.args.imgsz = self.model.imgsz
            self.model.eval()
            torch.set_num_threads(1)

    predictor = OpenVinoCpuPredictor(overrides={'model':str(weights), 'device':'cpu',
                                                'task':'detect', 'imgsz':input_size, 'verbose':False})
    predictor.setup_model(str(weights), verbose=False)
    detector._model.predictor = predictor
    return {'runtime_backend':'openvino', 'requested_device':'cpu',
            'execution_provider':'OpenVINOCPU', 'device':'cpu', 'fallback_reason':None,
            'runtime_properties':predictor.model.runtime_properties}
