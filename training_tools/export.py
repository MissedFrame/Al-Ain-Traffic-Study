"""Static FP32 ONNX probability export with explicitly CPU-only parity checks."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile

from .metrics import CLASS_ORDER
from .models import CANDIDATES, _cpu_torch

PARITY_ABSOLUTE_TOLERANCE = 1e-4
PARITY_RELATIVE_TOLERANCE = 1e-3


def export_model(model, regression_tensors, output_path, *, input_size=224,
                 run_openvino=True, threads=2):
    """Publish only after CPU PyTorch/ONNX/OpenVINO regression parity passes.

    Each regression item is CHW or batch-one NCHW; the graph is statically
    batch one and emits normalized probabilities in [LV, MV, HV, MC] order.
    This function does not select a model for release or touch live settings.
    """
    os.environ['CI'] = 'true'
    torch = _cpu_torch()
    import numpy as np
    if type(input_size) is not int or not 64 <= input_size <= 512 or input_size % 32:
        raise ValueError('Export input size must be a supported multiple of 32')
    if type(threads) is not int or not 1 <= threads <= 16 or not isinstance(run_openvino, bool):
        raise ValueError('Export threads/OpenVINO flags are invalid')
    if getattr(model, 'study_candidate', None) not in CANDIDATES:
        raise ValueError('Export requires a known scratch classifier architecture')
    if tuple(getattr(model, 'study_class_order', ())) != CLASS_ORDER:
        raise ValueError('Export model class order differs')
    for tensor in list(model.parameters()) + list(model.buffers()):
        if tensor.device.type != 'cpu' or (tensor.is_floating_point() and tensor.dtype != torch.float32):
            raise ValueError('Only CPU FP32 model tensors can be exported')
        if tensor.is_floating_point() and not torch.isfinite(tensor).all().item():
            raise ValueError('Cannot export non-finite model tensors')
    if not isinstance(regression_tensors, (list, tuple)) or not 1 <= len(regression_tensors) <= 32:
        raise ValueError('Provide 1–32 explicit regression crop tensors')
    crops = []
    for tensor in regression_tensors:
        if (not isinstance(tensor, torch.Tensor) or tensor.device.type != 'cpu'
                or tensor.dtype != torch.float32 or not torch.isfinite(tensor).all().item()):
            raise ValueError('Regression crops must be finite CPU FP32 tensors')
        tensor = tensor.unsqueeze(0) if tensor.ndim == 3 else tensor
        if tuple(tensor.shape) != (1, 3, input_size, input_size):
            raise ValueError('Regression crop shape must be CHW or static batch-one NCHW')
        crops.append(tensor.contiguous())
    output_path = Path(output_path)
    if output_path.suffix != '.onnx' or not output_path.parent.is_dir() or os.path.lexists(output_path):
        raise ValueError('ONNX output must be a new .onnx file in an existing run directory')
    from dataset_tools.paths import _absolute_path_without_reparse
    _absolute_path_without_reparse(output_path.parent)
    model.eval()

    class Probabilities(torch.nn.Module):
        def __init__(self, wrapped):
            super().__init__()
            self.model = wrapped

        def forward(self, images):
            return torch.softmax(self.model(images), dim=1)

    wrapper = Probabilities(model).eval()
    with torch.inference_mode():
        expected = [wrapper(crop).numpy() for crop in crops]
    for result in expected:
        if (result.shape != (1, 4) or result.dtype != np.float32
                or not np.isfinite(result).all() or (result < 0).any()
                or (result > 1).any() or not np.allclose(result.sum(axis=1), 1, atol=1e-5, rtol=0)):
            raise ValueError('PyTorch probability output is invalid')
    temporary = None
    report = {'schema_version': 1, 'valid': False, 'passed': False,
        'class_order': list(CLASS_ORDER), 'device': 'cpu', 'precision': 'float32',
        'input_shape': [1, 3, input_size, input_size], 'output_shape': [1, 4],
        'output_semantics': 'softmax_probabilities', 'opset': 17,
        'regression_crops': len(crops), 'absolute_tolerance': PARITY_ABSOLUTE_TOLERANCE,
        'relative_tolerance': PARITY_RELATIVE_TOLERANCE, 'runtimes': {},
        'errors': [], 'selected_for_release': False, 'project_acceptance_evaluated': False}
    try:
        with tempfile.NamedTemporaryFile(dir=output_path.parent, prefix='.classifier-export-',
                                         suffix='.onnx', delete=False) as stream:
            temporary = Path(stream.name)
        torch.onnx.export(wrapper, (crops[0],), str(temporary), export_params=True,
            opset_version=17, do_constant_folding=True, dynamo=False,
            input_names=['images'], output_names=['probabilities'], dynamic_axes=None,
            training=torch.onnx.TrainingMode.EVAL, verbose=False)
        import onnx
        graph = onnx.load(str(temporary), load_external_data=False)
        onnx.checker.check_model(graph)
        if any(initializer.data_type == onnx.TensorProto.FLOAT16 for initializer in graph.graph.initializer):
            raise ValueError('ONNX unexpectedly contains half-precision initializers')
        onnx.helper.set_model_props(graph, {'class_order': json.dumps(list(CLASS_ORDER)),
            'precision': 'float32', 'device': 'cpu', 'output_semantics': 'softmax_probabilities'})
        onnx.save_model(graph, str(temporary), save_as_external_data=False)
        import onnxruntime as ort
        options = ort.SessionOptions()
        options.intra_op_num_threads = threads
        options.inter_op_num_threads = 1
        options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        session = ort.InferenceSession(str(temporary), sess_options=options,
                                       providers=['CPUExecutionProvider'])
        if session.get_providers() != ['CPUExecutionProvider']:
            raise ValueError('ONNX Runtime did not select only CPU')
        if (session.get_inputs()[0].shape != report['input_shape']
                or session.get_inputs()[0].type != 'tensor(float)'
                or session.get_outputs()[0].shape != [1, 4]):
            raise ValueError('ONNX graph interface is not static FP32 with four outputs')
        runtime_outputs = {'onnxruntime_cpu': [
            session.run(['probabilities'], {'images': crop.numpy()})[0] for crop in crops]}
        report['onnxruntime_providers'] = session.get_providers()
        if run_openvino:
            import openvino as ov
            core = ov.Core()
            compiled = core.compile_model(str(temporary), 'CPU', {
                'INFERENCE_PRECISION_HINT': 'f32', 'INFERENCE_NUM_THREADS': threads,
                'NUM_STREAMS': 1, 'PERFORMANCE_HINT': 'LATENCY'})
            runtime_outputs['openvino_cpu'] = [
                compiled({'images': crop.numpy()})[compiled.output(0)] for crop in crops]
            report['openvino_execution_devices'] = list(compiled.get_property('EXECUTION_DEVICES'))
            if any(device != 'CPU' for device in report['openvino_execution_devices']):
                raise ValueError('OpenVINO did not select CPU exclusively')
            report['openvino_inference_precision'] = str(compiled.get_property('INFERENCE_PRECISION_HINT'))
        for runtime, outputs in runtime_outputs.items():
            max_absolute = 0.0
            top_matches = True
            numeric_matches = True
            for reference, actual in zip(expected, outputs, strict=True):
                if (actual.shape != (1, 4) or actual.dtype != np.float32 or not np.isfinite(actual).all()
                        or (actual < 0).any() or (actual > 1).any()
                        or not np.allclose(actual.sum(axis=1), 1, atol=1e-5, rtol=0)):
                    raise ValueError(f'{runtime} returned invalid probability output')
                max_absolute = max(max_absolute, float(np.max(np.abs(reference - actual))))
                top_matches &= bool(np.argmax(reference, axis=1)[0] == np.argmax(actual, axis=1)[0])
                numeric_matches &= bool(np.allclose(reference, actual,
                    atol=PARITY_ABSOLUTE_TOLERANCE, rtol=PARITY_RELATIVE_TOLERANCE))
            report['runtimes'][runtime] = {'max_absolute_error': max_absolute,
                'top_class_agreement': top_matches, 'numeric_tolerance_passed': numeric_matches}
            if not top_matches or not numeric_matches:
                report['errors'].append({'code': 'EXPORT_PARITY_FAILED', 'message': f'{runtime} failed the frozen parity gate'})
        if report['errors']:
            return report
        with temporary.open('rb+') as source:
            os.fsync(source.fileno())
        os.link(temporary, output_path)
        digest = hashlib.sha256()
        with output_path.open('rb') as source:
            while chunk := source.read(1024 * 1024):
                digest.update(chunk)
        report.update({'valid': True, 'passed': True, 'model_sha256': digest.hexdigest(),
                       'onnx_sha256': digest.hexdigest(), 'artifact': output_path.name})
        return report
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
