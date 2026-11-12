"""Verify the separate CPU-only environment without loading any model weights."""
from __future__ import annotations

import hashlib
import importlib.metadata as metadata
import json
import os
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
os.environ['CUDA_VISIBLE_DEVICES'] = ''
os.environ['YOLO_OFFLINE'] = 'true'
os.environ['YOLO_AUTOINSTALL'] = 'false'
os.environ['YOLO_CONFIG_DIR'] = str(PROJECT_ROOT / '.toolchain/training/ultralytics')
# Pinned OpenVINO initializes OVC telemetry on import. Its documented source
# opts out for CI processes before reading global consent; this process-local
# flag prevents any sender attempt without changing the user's consent files.
os.environ['CI'] = 'true'

EXPECTED = {
    'torch': '2.7.1+cpu', 'torchvision': '0.22.1+cpu',
    'ultralytics': '8.3.159', 'numpy': '1.26.4',
    'opencv-python': '4.10.0.84', 'onnx': '1.17.0',
    'onnxruntime': '1.22.0', 'openvino': '2026.4.1',
}


def main() -> int:
    import torch
    import torchvision
    import cv2
    import onnx
    import onnxruntime
    import openvino
    versions = {name: metadata.version(name) for name in EXPECTED}
    unexpected = {name: value for name, value in versions.items() if value != EXPECTED[name]}
    forbidden_packages = sorted(dist.metadata['Name'] for dist in metadata.distributions()
                                if dist.metadata.get('Name', '').lower().startswith(('nvidia-', 'tensorrt', 'cuda-')))
    cpu = torch.version.cuda is None and not torch.cuda.is_available()
    report = {
        'schema_version': 1, 'valid': cpu and not unexpected and not forbidden_packages,
        'python': sys.version.split()[0], 'versions': versions,
        'torch_cuda_build': torch.version.cuda, 'cuda_available': torch.cuda.is_available(),
        'forbidden_gpu_packages': forbidden_packages, 'unexpected_versions': unexpected,
        'onnxruntime_available_providers': onnxruntime.get_available_providers(),
        'openvino_target_device': 'CPU',
        'openvino_cpu_name': openvino.Core().get_property('CPU', 'FULL_DEVICE_NAME'),
        'lock_sha256': hashlib.sha256((PROJECT_ROOT / 'vision-training/uv.lock').read_bytes()).hexdigest(),
        'pretrained_weights_loaded': False,
        'model_training_started': False,
        'camera_started': False,
        'openvino_telemetry_disabled_in_process': True,
    }
    print(json.dumps(report, sort_keys=True))
    return 0 if report['valid'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
