"""Explicit CPU/FP32 OpenVINO adapter for the pinned OTVision predictor.

No AUTO device selection, GPU plugin selection, model conversion, quantization,
or downloads occur here. The same local ONNX model is compiled for CPU only.
"""
import ast
import time
from pathlib import Path

import numpy as np


def rgb_input(bgr):
    """One letterboxed uint8 BGR image to a contiguous float32 RGB batch."""
    rgb = bgr.transpose(2, 0, 1)[::-1][None]
    # Division follows the pinned predictors exactly. Multiplication by a
    # rounded float32 reciprocal differs for some pixel intensities.
    return np.divide(rgb, np.float32(255), dtype=np.float32, order="C")


def full_hd_input(image):
    """Exact centered 640-square input for the two pinned 1080p field detectors.

    The source scales uniformly to 640 x 360. Padding is constant, so write
    the final FP32 value directly and convert only the actual image pixels.
    Each in-flight inference owns a distinct output array.
    """
    if image.shape != (1080, 1920, 3) or image.dtype != np.uint8:
        raise ValueError("Expected a Full HD BGR8 image")
    output = np.empty((1, 3, 640, 640), dtype=np.float32)
    output[:, :, :140] = output[:, :, 500:] = np.float32(114) / np.float32(255)
    _write_full_hd_centers(image, output)
    return output


def _write_full_hd_centers(image, output):
    # At exactly 3:1 on both axes OpenCV's half-pixel mapping lands at
    # (dst + 0.5) * 3 - 0.5 = 3 * dst + 1. Each bilinear result therefore
    # has one unit coefficient. Read those centers without an intermediate
    # resized image. Keep true FP32 division rather than a rounded reciprocal.
    pixels = output[0, :, 140:500]
    pixels[:] = image[1::3, 1::3, ::-1].transpose(2, 0, 1)
    np.divide(pixels, np.float32(255), out=pixels)


def _detach_field_output(head, confidence):
    """Detach the pinned detector's candidates before reusing its request.

    The pinned YOLOv8 COCO postprocessor first selects anchors whose maximum
    class confidence strictly exceeds this threshold. Preserve every score,
    coordinate and original anchor order for NMS. Its six-column fast path
    denotes already-decoded output, so never produce that shape by filtering.
    """
    if head.shape != (1, 84, 8400) or head.dtype != np.float32 or confidence is None:
        return head.copy()
    indices = np.flatnonzero(head[0, 4:].max(axis=0) > np.float32(confidence))
    # At high density a full contiguous copy is cheaper than gathering most
    # columns and then repacking them. Both paths feed exactly the same NMS.
    if len(indices) == 6 or len(indices) > head.shape[-1] // 2:
        return head.copy()
    # Advanced indexing owns a separate buffer even if no anchors qualify.
    return np.ascontiguousarray(head[:, :, indices])


def configure_openvino_cpu(detector, weights: Path, threads: int, input_size: int = 640, core_type: str = 'any',
                           inference_requests: int = 1, input_height: int | None = None, streams: int | None = None):
    if type(inference_requests) is not int or inference_requests not in {1,2,3}:
        raise ValueError('Expected one to three CPU inference requests')
    if streams is not None and (type(streams) is not int or not 1 <= streams <= min(threads, inference_requests)):
        raise ValueError('CPU streams must fit the thread and inference request limits')
    if input_size not in {640,1280}:
        raise ValueError('Expected a validated static 640 or 1280 input size')
    if input_height is not None and (type(input_height) is not int or
                                     (input_height, input_size, inference_requests) != (384, 640, 1)):
        raise ValueError('Rectangular detection requires a serial 384 x 640 model')
    shape = (1, 3, input_height if input_height is not None else input_size, input_size)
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
                **({'NUM_STREAMS': str(streams)} if streams is not None else {}),
                'SCHEDULING_CORE_TYPE':'PCORE_ONLY' if core_type == 'performance' else 'ANY_CORE',
            })
            devices = list(self.compiled.get_property('EXECUTION_DEVICES'))
            if not devices or any(not str(device).startswith('CPU') for device in devices):
                raise RuntimeError(f'OpenVINO did not select CPU exclusively: {devices}')
            if tuple(self.compiled.input().shape) != shape or self.imgsz != list(shape[-2:]):
                raise RuntimeError('OpenVINO model input shape/metadata does not match the configured input size')
            road_users = {0: 'person', 1: 'bicycle', 2: 'car', 3: 'motorcycle', 5: 'bus', 7: 'truck'}
            if input_height is not None and (
                    self.stride != 32 or not isinstance(self.names, dict) or len(self.names) != 80
                    or any(self.names.get(idx) != name for idx, name in road_users.items())
                    or len(self.compiled.outputs) != 1
                    or self.compiled.input().element_type != ov.Type.f32
                    or self.compiled.output().element_type != ov.Type.f32
                    or tuple(self.compiled.output().shape) != (1, 84, 5040)):
                raise RuntimeError('Expected the FP32 384 x 640 YOLOv8n COCO detection head')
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
            if tuple(image.shape) != shape:
                raise RuntimeError(f'Expected a static input tensor of shape {shape}')
            started=time.perf_counter()
            self.request.infer({self.compiled.input():image.contiguous().numpy()}, share_inputs=True)
            # Give results their own storage: another inference must not modify
            # tensors retained by detector postprocessing or a previous result.
            result = [torch.from_numpy(np.array(self.request.get_output_tensor(index).data, copy=True))
                      for index in range(len(self.compiled.outputs))]
            self.last_forward_ms = (time.perf_counter()-started)*1000
            return result

        def warmup(self, imgsz=None):
            self(torch.zeros(imgsz or shape, dtype=torch.float32))

    class OpenVinoCpuPredictor(DetectionPredictor):
        def prepare_field_input(self, image, spare):
            if (image.shape != (1080, 1920, 3) or image.dtype != np.uint8 or
                    shape[-2:] != (640, 640) or list(self.imgsz) != [640, 640]):
                return None
            if spare is None:
                return torch.from_numpy(full_hd_input(image))
            # The field queue returns a slot only after postprocessing.
            # Its constant top and bottom padding are already initialized.
            _write_full_hd_centers(image, spare.numpy())
            return spare

        def detach_field_output(self, head):
            # Only plain detection can discard anchor indices. Feature lookup,
            # segmentation and end-to-end networks require the original layout.
            if (self.args.task != "detect" or getattr(self, "_feats", None) is not None
                    or getattr(self.model, "end2end", False)):
                return head.copy()
            return _detach_field_output(head, self.args.conf)

        def setup_source(self, source):
            # OTVision passes a scalar imgsz on every predict() call. Restore
            # (height, width) before Ultralytics sets up letterbox and warmup.
            # Its native postprocessor maps boxes back to the original frame.
            if input_height is not None:
                self.args.imgsz = list(shape[-2:])
            return super().setup_source(source)

        def preprocess(self,*args,**kwargs):
            started=time.perf_counter()
            images = args[0] if len(args) == 1 and not kwargs else None
            if (isinstance(images, list) and len(images) == 1
                    and isinstance(images[0], np.ndarray) and images[0].dtype == np.uint8
                    and images[0].ndim == 3 and images[0].shape[2] == 3):
                # Retain the predictor's exact letterbox. Convert one BGR frame
                # directly to contiguous RGB NCHW, avoiding stack and uint8 copies.
                if (images[0].shape == (1080, 1920, 3) and shape[-2:] == (640, 640)
                        and list(self.imgsz) == [640, 640]):
                    result = torch.from_numpy(full_hd_input(images[0]))
                else:
                    result = torch.from_numpy(rgb_input(self.pre_transform(images)[0]))
            else:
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
