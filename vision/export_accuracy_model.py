"""Export a pinned official CPU checkpoint; retain local artifact provenance."""
from pathlib import Path
import argparse, hashlib, json, os
import shutil, tempfile
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[1]
os.environ['CUDA_VISIBLE_DEVICES'] = ''
os.environ['YOLO_AUTOINSTALL'] = 'false'
os.environ['YOLO_CONFIG_DIR'] = str(ROOT / 'data/runtime/ultralytics')

def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model', choices=['yolov8s','yolov8m','yolov8m-1280'], required=True)
    parser.add_argument('--local-manifest', type=Path, help='Save regenerated provenance outside the source manifest')
    args = parser.parse_args()
    manifest_path = ROOT / 'models' / f'model-manifest-{args.model}.json'
    manifest = json.loads(manifest_path.read_text(encoding='utf-8-sig'))
    source = ROOT / manifest['weights']['file']
    artifact = ROOT / manifest['onnx_export']['file']
    source.resolve().relative_to((ROOT/'models/weights').resolve())
    artifact.resolve().relative_to((ROOT/'models/weights').resolve())
    input_size=manifest['onnx_export']['input_size']
    if input_size not in {640,1280}:
        raise SystemExit('Unsupported export input size')
    if sha256(source) != manifest['weights']['sha256']:
        raise SystemExit('Checkpoint hash mismatch; refusing export')
    if artifact.is_file() and sha256(artifact) == manifest['onnx_export']['sha256'] and args.local_manifest is None:
        print('Verified existing CPU ONNX:', artifact)
        return
    import torch
    import onnx
    from onnx_artifact import stable_bytes
    from ultralytics import YOLO
    torch.set_num_threads(4)
    temporary_root=ROOT/'output/vision/model-export-tmp'
    temporary_root.resolve().relative_to(ROOT.resolve())
    temporary_root.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='traffic-model-export-',dir=temporary_root) as directory:
        Path(directory).resolve().relative_to(temporary_root.resolve())
        temporary_source=Path(directory)/source.name
        shutil.copyfile(source,temporary_source)
        result = Path(YOLO(str(temporary_source)).export(format='onnx',imgsz=input_size,opset=12,
                     simplify=False,dynamic=False,device='cpu',batch=1))
        onnx.checker.check_model(str(result))
        model = onnx.load(str(result),load_external_data=False)
        dims = [d.dim_value for d in model.graph.input[0].type.tensor_type.shape.dim]
        if dims != [1,3,input_size,input_size]:
            raise SystemExit('Unexpected exported input dimensions')
        if args.local_manifest is not None:
            result.write_bytes(stable_bytes(model))
        shutil.copyfile(result,artifact)
    # Keep regenerated provenance in the local receipt for Studio exports.
    manifest['onnx_export'].update(sha256=sha256(artifact),bytes=artifact.stat().st_size,
        regenerated_at=datetime.now(timezone.utc).isoformat())
    receipt = args.local_manifest or manifest_path
    receipt.write_text(json.dumps(manifest,indent=2)+'\n',encoding='utf-8')
    print('Validated CPU FP32 ONNX export:', artifact)

if __name__ == '__main__':
    main()
