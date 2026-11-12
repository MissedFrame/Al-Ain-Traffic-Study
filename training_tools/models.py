"""Scratch-only classifier constructors and hash-verified CPU checkpoints."""
from __future__ import annotations

import hashlib
import math
import os
import pickle
from pathlib import Path
import random
import re
import zipfile

from .metrics import CLASS_ORDER

CANDIDATES = ('mobilenet_v3_small', 'yolov8n_cls')
MAX_CHECKPOINT_BYTES = 128 * 1024 * 1024


def _cpu_torch():
    import torch
    if torch.version.cuda is not None or getattr(torch.version, 'hip', None) is not None:
        raise ValueError('Only the locked CPU-only PyTorch build is supported')
    return torch


def configure_cpu(threads=4, seed=42):
    if type(threads) is not int or not 1 <= threads <= 16:
        raise ValueError('threads must be an integer between 1 and 16')
    if type(seed) is not int or not 0 <= seed <= 2**31 - 1:
        raise ValueError('seed must be a bounded nonnegative integer')
    os.environ['CUDA_VISIBLE_DEVICES'] = ''
    # Pinned OpenVINO OVC uses disable_in_ci=True even for Core imports.
    # Its supported process-only guard suppresses telemetry without changing
    # the user's global consent file or issuing an opt-out network event.
    os.environ['CI'] = 'true'
    os.environ['HIP_VISIBLE_DEVICES'] = ''
    os.environ['YOLO_OFFLINE'] = 'true'
    os.environ['YOLO_AUTOINSTALL'] = 'false'
    os.environ['ONEDNN_DEFAULT_FPMATH_MODE'] = 'STRICT'
    os.environ['DNNL_DEFAULT_FPMATH_MODE'] = 'STRICT'
    os.environ['YOLO_CONFIG_DIR'] = str(Path(__file__).resolve().parents[1] / '.toolchain/training/ultralytics')
    torch = _cpu_torch()
    import numpy as np
    import cv2
    cv2.setNumThreads(1)
    torch.set_num_threads(threads)
    if torch.get_num_interop_threads() != 1:
        try:
            torch.set_num_interop_threads(1)
        except RuntimeError as exc:
            raise ValueError('Configure CPU interop threads before any parallel tensor work') from exc
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    torch.use_deterministic_algorithms(True)
    torch.set_float32_matmul_precision('highest')
    return {'torch_version': str(torch.__version__), 'device': 'cpu', 'precision': 'float32',
        'cuda_build': torch.version.cuda, 'threads': torch.get_num_threads(),
        'interop_threads': torch.get_num_interop_threads(), 'seed': seed,
        'deterministic_algorithms': torch.are_deterministic_algorithms_enabled(),
        'float32_matmul_precision': torch.get_float32_matmul_precision(),
        'onednn_fpmath_mode': 'STRICT',
        'telemetry_policy': 'upstream_CI_guard_and_YOLO_OFFLINE_process_only',
        'data_loader_workers': 0, 'pretrained_weights': None}


def create_model(candidate='mobilenet_v3_small'):
    """Construct architecture code locally, with no pretrained checkpoint path."""
    if candidate not in CANDIDATES:
        raise ValueError('Unknown scratch classifier candidate')
    os.environ['CI'] = 'true'
    torch = _cpu_torch()
    if candidate == 'mobilenet_v3_small':
        from torchvision.models import mobilenet_v3_small
        model = mobilenet_v3_small(weights=None, num_classes=4)
    else:
        os.environ['YOLO_OFFLINE'] = 'true'
        os.environ['YOLO_AUTOINSTALL'] = 'false'
        os.environ['YOLO_CONFIG_DIR'] = str(Path(__file__).resolve().parents[1] / '.toolchain/training/ultralytics')
        import ultralytics
        import yaml
        from ultralytics.nn.tasks import ClassificationModel
        source = Path(ultralytics.__file__).parent / 'cfg/models/v8/yolov8-cls.yaml'
        with source.open(encoding='utf-8') as stream:
            architecture = yaml.safe_load(stream)
        architecture['scale'] = 'n'
        architecture['nc'] = 4
        network = ClassificationModel(cfg=architecture, nc=4, verbose=False)

        class RawLogits(torch.nn.Module):
            def __init__(self, wrapped):
                super().__init__()
                self.network = wrapped

            def forward(self, inputs):
                output = self.network(inputs)
                # Native YOLO classification returns logits in train mode and
                # (probabilities, logits) in evaluation mode in the pinned build.
                return output[1] if isinstance(output, tuple) else output

        model = RawLogits(network)
    model = model.to(device='cpu', dtype=torch.float32)
    model.study_candidate = candidate
    model.study_class_order = CLASS_ORDER
    return model


def _sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as source:
        before = os.fstat(source.fileno())
        if before.st_size > MAX_CHECKPOINT_BYTES:
            raise ValueError('Checkpoint exceeds the 128 MiB bound')
        total = 0
        while chunk := source.read(1024 * 1024):
            total += len(chunk)
            if total > MAX_CHECKPOINT_BYTES:
                raise ValueError('Checkpoint grew beyond the 128 MiB bound')
            digest.update(chunk)
        after = os.fstat(source.fileno())
    identity = lambda info: (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    if identity(before) != identity(after):
        raise ValueError('Checkpoint changed during hashing')
    return digest.hexdigest()


def save_checkpoint(model, path, *, candidate, input_size=224):
    """Write a new tensor-only state dictionary; never serialize the model object."""
    torch = _cpu_torch()
    if candidate not in CANDIDATES or getattr(model, 'study_candidate', None) != candidate:
        raise ValueError('Checkpoint candidate differs from model architecture')
    if type(input_size) is not int or input_size < 64 or input_size > 512 or input_size % 32:
        raise ValueError('Input size must be a multiple of 32 between 64 and 512')
    state = dict(model.state_dict())
    for tensor in state.values():
        if tensor.device.type != 'cpu' or (tensor.is_floating_point() and tensor.dtype != torch.float32):
            raise ValueError('Only CPU FP32 state tensors can be saved')
        if tensor.is_floating_point() and not torch.isfinite(tensor).all().item():
            raise ValueError('Checkpoint contains non-finite tensors')
    payload = {'schema_version': 1, 'candidate': candidate, 'class_order': list(CLASS_ORDER),
        'input_size': input_size, 'state_dict': state, 'device': 'cpu',
        'precision': 'float32', 'pretrained_weights': None}
    path = Path(path)
    with path.open('xb') as output:
        torch.save(payload, output)
        output.flush()
        os.fsync(output.fileno())
    if path.stat().st_size > MAX_CHECKPOINT_BYTES:
        raise ValueError('Checkpoint exceeds the 128 MiB bound; partial run is retained for audit')
    return _sha256(path)


def load_checkpoint(path, *, expected_sha256, candidate=None):
    """Load only a hash-authorized tensor payload with the locked CPU loader."""
    torch = _cpu_torch()
    if not isinstance(expected_sha256, str) or not re.fullmatch(r'[a-f0-9]{64}', expected_sha256):
        raise ValueError('Expected checkpoint SHA-256 must be explicit lowercase hex')
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_CHECKPOINT_BYTES:
        raise ValueError('Checkpoint must be a bounded local regular file')
    if _sha256(path) != expected_sha256:
        raise ValueError('Checkpoint hash differs from authorized artifact')
    try:
        with zipfile.ZipFile(path) as archive:
            entries = archive.infolist()
            if len(entries) > 20_000 or sum(entry.file_size for entry in entries) > MAX_CHECKPOINT_BYTES:
                raise ValueError('Checkpoint archive exceeds tensor payload bounds')
    except zipfile.BadZipFile as exc:
        raise ValueError('Expected a current tensor-only checkpoint archive') from exc
    try:
        payload = torch.load(path, map_location='cpu', weights_only=True)
    except (pickle.UnpicklingError, RuntimeError, EOFError, UnicodeDecodeError, KeyError) as exc:
        raise ValueError('Tensor-only checkpoint could not be loaded safely') from exc
    if not isinstance(payload, dict) or set(payload) != {
            'schema_version', 'candidate', 'class_order', 'input_size', 'state_dict',
            'device', 'precision', 'pretrained_weights'}:
        raise ValueError('Checkpoint fields do not match the local format')
    if (type(payload['schema_version']) is not int or payload['schema_version'] != 1
            or payload['candidate'] not in CANDIDATES or payload['class_order'] != list(CLASS_ORDER)
            or payload['device'] != 'cpu' or payload['precision'] != 'float32'
            or payload['pretrained_weights'] is not None):
        raise ValueError('Checkpoint schema, class order, CPU or scratch provenance differs')
    size = payload['input_size']
    if type(size) is not int or not 64 <= size <= 512 or size % 32:
        raise ValueError('Checkpoint input dimensions are invalid')
    if candidate is not None and payload['candidate'] != candidate:
        raise ValueError('Checkpoint candidate differs from requested architecture')
    model = create_model(payload['candidate'])
    expected = model.state_dict()
    state = payload['state_dict']
    if not isinstance(state, dict) or set(state) != set(expected):
        raise ValueError('Checkpoint tensor names differ from architecture')
    for name, tensor in state.items():
        if (not isinstance(tensor, torch.Tensor) or tensor.device.type != 'cpu'
                or tensor.shape != expected[name].shape or tensor.dtype != expected[name].dtype):
            raise ValueError('Checkpoint tensor shape, device or dtype differs from architecture')
        if tensor.is_floating_point() and not torch.isfinite(tensor).all().item():
            raise ValueError('Checkpoint tensor contains non-finite values')
    model.load_state_dict(state, strict=True)
    model.eval()
    model.training_input_size = size
    if _sha256(path) != expected_sha256:
        raise ValueError('Checkpoint changed during loading')
    return model
