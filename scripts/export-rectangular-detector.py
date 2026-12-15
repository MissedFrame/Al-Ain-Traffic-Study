"""Export the optional 384 x 640 CPU detector from the verified local YOLOv8n checkpoint.

Run with scripts/run-python.py --venv vision-openvino/.venv -- scripts/export-rectangular-detector.py.
This leaves the production ONNX and model manifest in place.
"""
import ast
import hashlib
import json
import os
from pathlib import Path
import tempfile

ROOT = Path(__file__).resolve().parents[1]
MODELS = ROOT / 'models'
OUTPUT = MODELS / 'weights/candidates/yolov8n-384x640.onnx'


def main():
    manifest = json.loads((MODELS / 'model-manifest.json').read_text(encoding='utf-8-sig'))
    checkpoint = (MODELS / 'weights/yolov8n.pt').read_bytes()
    digest = hashlib.sha256(checkpoint).hexdigest()
    if digest != manifest['sha256'] or digest != manifest['onnx_export']['source_sha256']:
        raise SystemExit('Local YOLOv8n checkpoint failed SHA-256 verification')

    os.environ['CUDA_VISIBLE_DEVICES'] = ''
    os.environ['YOLO_AUTOINSTALL'] = 'false'
    os.environ['YOLO_CONFIG_DIR'] = str(ROOT / 'data/runtime/ultralytics')
    import onnx
    import torch
    from ultralytics import YOLO

    torch.set_num_threads(1)
    OUTPUT.parent.resolve().relative_to(MODELS.resolve())
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='yolo-rect-', dir=OUTPUT.parent) as tmp:
        source = Path(tmp) / 'yolov8n.pt'
        source.write_bytes(checkpoint)
        path = Path(YOLO(str(source)).export(format='onnx', imgsz=[384, 640], opset=12,
                    simplify=False, dynamic=False, device='cpu', batch=1, half=False, nms=False))
        model = onnx.load(str(path), load_external_data=False)
        metadata = {p.key: p.value for p in model.metadata_props if p.key != 'date'}
        metadata['source_sha256'] = digest
        onnx.helper.set_model_props(model, metadata)
        onnx.checker.check_model(model)
        if ast.literal_eval(metadata['imgsz']) != [384, 640]:
            raise SystemExit('Expected static 384 x 640 ONNX metadata')
        for tensors, shape in [(model.graph.input, [1, 3, 384, 640]), (model.graph.output, [1, 84, 5040])]:
            if len(tensors) != 1:
                raise SystemExit('Expected one ONNX input and one output')
            tensor = tensors[0].type.tensor_type
            if tensor.elem_type != onnx.TensorProto.FLOAT or [d.dim_value for d in tensor.shape.dim] != shape:
                raise SystemExit(f'Expected an FP32 tensor with shape {shape}')
        onnx.save(model, str(path))
        sha = hashlib.sha256(path.read_bytes()).hexdigest()
        if OUTPUT.exists():
            if OUTPUT.is_symlink() or hashlib.sha256(OUTPUT.read_bytes()).hexdigest() != sha:
                raise SystemExit(f'A different candidate already exists at {OUTPUT}. Preserve it before re-exporting.')
        else:
            path.rename(OUTPUT)
        print(f'Verified {OUTPUT} SHA-256 {sha}')


if __name__ == '__main__':
    main()
