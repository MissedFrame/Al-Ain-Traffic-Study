"""Configured ORT sessions, kept inside each isolated inference worker."""
from pathlib import Path
from typing import Any
import os

import numpy as np

_DLL_HANDLES: dict[str, Any] = {}
_CUDA_TF32 = 0


def prepare_dll_search_path(ort_module: Any) -> None:
    """Expose late-loaded NVIDIA sublibraries only inside this worker process."""
    module_file = getattr(ort_module, '__file__', None)
    if os.name != 'nt' or not module_file:
        return
    nvidia_root = Path(module_file).resolve().parents[1] / 'nvidia'
    if not nvidia_root.is_dir():
        return
    paths = [str(path.resolve()) for path in sorted(nvidia_root.glob('*/bin')) if path.is_dir()]
    current = os.environ.get('PATH', '').split(os.pathsep)
    additions = [path for path in paths if path not in current]
    if additions:
        os.environ['PATH'] = os.pathsep.join(additions + current)
    for path in paths:
        if path not in _DLL_HANDLES:
            _DLL_HANDLES[path] = os.add_dll_directory(path)


def create_session(weights: Path, threads: int, device: str, *, allow_cpu_fallback: bool = False,
                   ort_module: Any = None, profile_prefix: str | None = None,
                   use_tf32: int = _CUDA_TF32):
    if device not in {'cpu', 'cuda'} or not 1 <= threads <= 16:
        raise ValueError('Expected cpu/cuda device and 1..16 CPU threads')
    if type(use_tf32) is not int or use_tf32 not in (0, 1) or (use_tf32 and device != 'cuda'):
        raise ValueError('TF32 requires CUDA and an explicit 0 or 1 option')
    if ort_module is None:
        import onnxruntime as ort_module
    ort = ort_module
    options = ort.SessionOptions()
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    options.add_session_config_entry('session.intra_op.allow_spinning', '0')
    options.add_session_config_entry('session.inter_op.allow_spinning', '0')
    if profile_prefix:
        options.enable_profiling = True
        options.profile_file_prefix = profile_prefix
    reason = None
    actual = device
    session = None
    if device == 'cuda':
        try:
            prepare_dll_search_path(ort)
            ort.preload_dlls(directory='')
            if 'CUDAExecutionProvider' not in ort.get_available_providers():
                raise RuntimeError('CUDAExecutionProvider is unavailable in this runtime')
            session = ort.InferenceSession(str(weights), sess_options=options, providers=[
                ('CUDAExecutionProvider', {'device_id': 0, 'use_tf32': use_tf32,
                  'gpu_mem_limit': 2 * 1024**3, 'arena_extend_strategy': 'kSameAsRequested',
                  'cudnn_conv_algo_search': 'HEURISTIC', 'do_copy_in_default_stream': 1}),
                'CPUExecutionProvider',
            ])
            if session.get_providers()[0] != 'CUDAExecutionProvider':
                raise RuntimeError('CUDA session initialization returned CPU fallback')
            session.disable_fallback()
        except Exception as exc:
            if not allow_cpu_fallback:
                raise RuntimeError('CUDA initialization failed; check the GPU environment and driver. '
                                   f'CPU fallback is disabled ({type(exc).__name__}).') from exc
            reason = f'CUDA initialization failed ({type(exc).__name__}); running on CPU.'
            actual = 'cpu'
            session = None
    if session is None:
        session = ort.InferenceSession(str(weights), sess_options=options, providers=['CPUExecutionProvider'])
    runtime = {'runtime_backend': 'onnxruntime', 'requested_device': device,
               'execution_provider': session.get_providers()[0],
               'device': 'cuda:0' if actual == 'cuda' else 'cpu', 'fallback_reason': reason}
    if actual == 'cuda':
        runtime['use_tf32'] = use_tf32
    return session, runtime


def configure_onnx(detector, weights: Path, threads: int, device: str, *, input_size: int = 640,
                   allow_cpu_fallback: bool = False, use_tf32: int = _CUDA_TF32):
    if type(input_size) is not int or input_size not in {640, 1280}:
        raise ValueError('Expected a validated static 640 or 1280 input size')
    input_shape = (1, 3, input_size, input_size)
    import torch
    from ultralytics.models.yolo.detect import DetectionPredictor

    class ConfiguredOnnxPredictor(DetectionPredictor):
        def setup_model(self, model, verbose=True):
            super().setup_model(model, verbose=verbose)
            backend = self.model
            if not backend.onnx or backend.dynamic or backend.fp16:
                raise RuntimeError('Session adapter requires the pinned static FP32 ONNX model')
            # Upstream select_device('cpu') hides all CUDA devices while setting
            # up CPU tensors. The ORT inference provider still needs GPU 0.
            if device == 'cuda':
                os.environ['CUDA_VISIBLE_DEVICES'] = '0'
            session, self.runtime_info = create_session(weights, threads, device,
                                                        allow_cpu_fallback=allow_cpu_fallback, use_tf32=use_tf32)
            def install(session):
                inputs = session.get_inputs()
                if (len(inputs) != 1 or inputs[0].type != 'tensor(float)' or
                        tuple(inputs[0].shape or ()) != input_shape):
                    raise RuntimeError('ONNX input shape/type does not match the configured static FP32 image size')
                outputs = session.get_outputs()
                if len(outputs) != len(backend.bindings):
                    raise RuntimeError('ONNX output bindings changed; review the pinned adapter')
                binding = session.io_binding()
                for output, tensor in zip(outputs, backend.bindings):
                    if output.type != 'tensor(float)' or tuple(output.shape) != tuple(tensor.shape):
                        raise RuntimeError('ONNX output shape/type changed; review the pinned adapter')
                    binding.bind_output(name=output.name, device_type='cpu', device_id=0,
                                        element_type=np.float32, shape=tuple(tensor.shape), buffer_ptr=tensor.data_ptr())
                backend.session = session
                backend.io = binding
            install(session)
            self.args.imgsz = input_size
            torch.set_num_threads(1)
            if self.runtime_info['device'] == 'cuda:0':
                try:
                    # Exercise actual GPU kernels and lazy cuDNN sublibraries
                    # before reporting readiness; no camera/source is opened.
                    backend(torch.zeros(input_shape, dtype=torch.float32))
                except Exception as exc:
                    if not allow_cpu_fallback:
                        raise RuntimeError('CUDA model warm-up failed; CPU fallback is disabled') from exc
                    session, self.runtime_info = create_session(weights, threads, 'cpu')
                    self.runtime_info.update(requested_device='cuda',
                        fallback_reason=f'CUDA warm-up failed ({type(exc).__name__}); running on CPU.')
                    install(session)

    predictor = ConfiguredOnnxPredictor(overrides={'model': str(weights), 'device': 'cpu',
                                                   'task': 'detect', 'imgsz': input_size, 'verbose': False})
    predictor.setup_model(model=str(weights), verbose=False)
    detector._model.predictor = predictor
    return predictor.runtime_info
