"""Verify or build the pinned live detector without modifying the release manifest."""
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

import onnx

from onnx_artifact import stable_bytes

ROOT = Path(__file__).resolve().parents[1]


def export(checkpoint):
    os.environ['CUDA_VISIBLE_DEVICES'] = ''
    os.environ['YOLO_AUTOINSTALL'] = 'false'
    os.environ['YOLO_CONFIG_DIR'] = str(ROOT / 'data/runtime/ultralytics')
    import torch
    from ultralytics import YOLO

    torch.set_num_threads(4)
    result = YOLO(str(checkpoint)).export(format='onnx', imgsz=640, opset=12,
                                         simplify=False, dynamic=False, device='cpu', batch=1)
    return Path(result)


def prepare(root):
    manifest = json.loads((root / 'models/model-manifest.json').read_text(encoding='utf-8-sig'))
    reference = manifest['onnx_export']
    source = root / 'models/weights/yolov8n.pt'
    target = source.with_suffix('.onnx')
    if sha256(source.read_bytes()).hexdigest() != manifest['sha256'] or manifest['sha256'] != reference['source_sha256']:
        raise SystemExit('Source checkpoint hash mismatch')
    if target.is_symlink():
        raise SystemExit('Refusing a linked ONNX model')

    with TemporaryDirectory(dir=source.parent, prefix='nano-') as tmp:
        if target.is_file():
            # Old studies refer to exact model bytes. Never rewrite them on upgrade.
            candidate = target
        else:
            checkpoint = Path(tmp) / source.name
            shutil.copyfile(source, checkpoint)
            candidate = export(checkpoint)
        normalized = stable_bytes(onnx.load(str(candidate), load_external_data=False))
        digest = sha256(normalized).hexdigest()
        # Layer fusion at export is not bit-identical across hosts, so each
        # reviewed host build is published beside the original reference.
        accepted = {reference['sha256'], *(build['sha256'] for build in reference.get('additional_builds', ()))}
        if digest not in accepted:
            raise SystemExit(f'ONNX content mismatch: {digest}. Check the pinned vision environment. '
                             'Preserve any existing model before rebuilding in a clean checkout.')
        if candidate != target:
            candidate.write_bytes(normalized)
            candidate.rename(target)

    # The local receipt identifies the bytes used by this installation, including
    # a preserved timestamp on a pre-existing, otherwise identical export.
    receipt = root / '.toolchain/local-model-manifest.json'
    reference['canonical_sha256'] = digest
    reference['sha256'] = sha256(target.read_bytes()).hexdigest()
    receipt.parent.mkdir(exist_ok=True)
    receipt.write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
    print('Verified CPU ONNX:', target, reference['sha256'])


if __name__ == '__main__':
    prepare(ROOT)
