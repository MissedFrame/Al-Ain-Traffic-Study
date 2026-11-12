"""Reproduce the local CPU ONNX artifact; never opens video/camera input."""
import os
from pathlib import Path
import hashlib
import json

ROOT = Path(__file__).resolve().parents[1]
os.environ['CUDA_VISIBLE_DEVICES'] = ''
os.environ['YOLO_AUTOINSTALL'] = 'false'
os.environ['YOLO_CONFIG_DIR'] = str(ROOT / 'data/runtime/ultralytics')
import torch
import onnx
from ultralytics import YOLO

torch.set_num_threads(4)
weights = ROOT / 'models/weights/yolov8n.pt'
if hashlib.sha256(weights.read_bytes()).hexdigest() != 'f59b3d833e2ff32e194b5bb8e08d211dc7c5bdf144b90d2c8412c47ccfc83b36':
    raise SystemExit('Source checkpoint hash mismatch')
result = YOLO(str(weights)).export(format='onnx', imgsz=640, opset=12, simplify=False, dynamic=False, device='cpu', batch=1)
artifact = Path(result)
onnx.checker.check_model(str(artifact))
manifest_path = ROOT / 'models/model-manifest.json'
manifest = json.loads(manifest_path.read_text(encoding='utf-8-sig'))
manifest['onnx_export'] = {
    'file': 'weights/yolov8n.onnx', 'sha256': hashlib.sha256(artifact.read_bytes()).hexdigest(),
    'source_sha256': manifest['sha256'], 'opset':12, 'input_size':640, 'dynamic':False,
    'onnx_version':onnx.__version__, 'ultralytics_version':'8.3.159', 'license':'AGPL-3.0',
}
manifest_path.write_text(json.dumps(manifest,indent=2)+'\n',encoding='utf-8')
print('Validated CPU ONNX export:', artifact)
