"""Benchmark factories for the RT-DETRv2-X checkpoints, sharing the production UVH-26 predict path.

Each factory has the signature and return behaviour of
study_classification.uvh26_detector.create_detector, so a runner can load one
by dotted path, for example classifier_benchmark.detector_adapters:create_bmd45_x.
"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import Path

from study_classification import uvh26_detector as production

SETUP_COMMAND = 'scripts/setup-benchmark-detectors.py'
UVH26_LABELS = ('Hatchback', 'Sedan', 'SUV', 'MUV', 'Bus', 'Truck', 'Three-wheeler', 'Two-wheeler', 'LCV',
                'Mini-bus', 'Tempo-traveller', 'Bicycle', 'Van', 'Others')
BMD45_MODEL_ID = 'iisc-aim/BMD-45'
BMD45_MODEL_REVISION = 'ec06f3dfbc5c896100265d38917cd49a996f41ec'
BMD45_ANNOTATION_REVISION = '3e3f6a0b4834d282890c34986216c487914c5dff'


@dataclass(frozen=True)
class Asset:
    repository: str
    revision: str
    remote_path: str
    sha256: str
    byte_count: int

    @property
    def url(self) -> str:
        return f'https://huggingface.co/{self.repository}/resolve/{self.revision}/{self.remote_path}?download=true'


@dataclass(frozen=True)
class CheckpointSpecification:
    name: str
    model: str
    directory: Path
    checkpoint: str
    configuration: str
    labels: str
    assets: dict[str, Asset]
    variant: str
    published_labels: tuple[str, ...]
    first_class_identifier: int
    annotation_revision: str
    unlisted_labels: tuple[str, ...] = ()


# The unified configuration published beside the UVH-26 weights. Its r101vd variant
# is the RT-DETRv2-X architecture; the file's own active variant is r50vd.
_ARCHITECTURE = Asset(production.MODEL_ID, production.MODEL_REVISION, 'configs/rtdetrv2_x.yaml',
                      '2f9cc017867c06a3e69ee81c4b6fb48f5ad1dc85e9bb77d6082de594104b4290', 5_629)

UVH26_X = CheckpointSpecification(
    name='UVH-26 RT-DETRv2-X',
    model=f'{production.MODEL_ID}/UVH-26-MV-RT-DETRv2-X.pth',
    directory=Path('.toolchain/uvh26-x'),
    checkpoint='UVH-26-MV-RT-DETRv2-X.pth',
    configuration='rtdetrv2_x.yaml',
    labels=production.LABELS,
    assets={
        'UVH-26-MV-RT-DETRv2-X.pth': Asset(
            production.MODEL_ID, production.MODEL_REVISION, 'weights/RT-DETRv2-X/UVH-26-MV-RT-DETRv2-X.pth',
            'c61d628b65b7d5a4488ba471e780fb90d0c6b737fefeee459c4092463b7a165b', 1_225_742_597),
        'rtdetrv2_x.yaml': _ARCHITECTURE,
        production.LABELS: Asset(production.MODEL_ID, production.MODEL_REVISION, production.LABELS,
                                 production.ASSETS[production.LABELS][1], 107),
    },
    variant='r101vd',
    published_labels=UVH26_LABELS,
    first_class_identifier=1,
    annotation_revision=production.ANNOTATION_REVISION,
)

# BMD-45 publishes only an override file that includes upstream's r50vd base. The
# overrides equal the r101vd variant above, so one architecture file serves both.
BMD45_X = CheckpointSpecification(
    name='BMD-45 RT-DETRv2-X',
    model=f'{BMD45_MODEL_ID}/weights/RT-DETRv2/best.pth',
    directory=Path('.toolchain/bmd45'),
    checkpoint='BMD-45-RT-DETRv2-X.pth',
    configuration='rtdetrv2_x.yaml',
    labels='bmd_classes.txt',
    assets={
        'BMD-45-RT-DETRv2-X.pth': Asset(
            BMD45_MODEL_ID, BMD45_MODEL_REVISION, 'weights/RT-DETRv2/best.pth',
            'c8dfcace8630fd6ca6f03eb501f09a46fd642ea1725e089edfa6a161cc2a88fd', 1_225_709_829),
        'rtdetrv2_x.yaml': _ARCHITECTURE,
        'bmd_classes.txt': Asset(BMD45_MODEL_ID, BMD45_MODEL_REVISION, 'bmd_classes.txt',
                                 '0f3f6b445c5c055dee269ad5e400fa0a6d152f9e9a2bd4cb82041e8fd1c9539b', 100),
    },
    variant='r101vd',
    published_labels=UVH26_LABELS[:13],
    first_class_identifier=0,
    annotation_revision=BMD45_ANNOTATION_REVISION,
    # The checkpoint has a fourteenth logit that bmd_classes.txt and the released annotations
    # leave out. The dataset card names category 13 Other.
    unlisted_labels=('Other',),
)


def class_identifiers(specification: CheckpointSpecification) -> dict[int, str]:
    labels = specification.published_labels + specification.unlisted_labels
    return dict(enumerate(labels, start=specification.first_class_identifier))


def verified_checkpoint(path: Path, asset: Asset) -> BytesIO:
    """Read the pinned weights once and serve Torch's seeks from the verified bytes."""
    error = f'Benchmark detector asset missing or changed: {path.name}. Run {SETUP_COMMAND}.'
    if not path.is_file() or path.stat().st_size != asset.byte_count:
        raise RuntimeError(error)
    with path.open('rb') as stream:
        payload = stream.read(asset.byte_count + 1)
    if len(payload) != asset.byte_count or sha256(payload).hexdigest() != asset.sha256:
        raise RuntimeError(error)
    return BytesIO(payload)


class RTDETRv2Detector(production.UVH26Detector):
    """Load another pinned checkpoint; every prediction method is inherited unchanged."""

    def __init__(self, specification: CheckpointSpecification, repo_root: Path, device: str):
        # The parent constructor is tied to the S checkpoint, so this one replaces it without calling it.
        import torch
        import yaml
        from PIL import Image
        from torchvision.transforms import Compose, Resize, ToTensor

        assets = repo_root / specification.directory
        self._torch = torch
        self._from_rgb = Image.fromarray
        self._device = torch.device(device)
        if self._device.type == 'cuda' and not torch.cuda.is_available():
            raise RuntimeError('CUDA is unavailable in this UVH-26 environment. Use its CUDA runtime or choose cpu.')

        classes = tuple((assets / specification.labels).read_text(encoding='utf-8').splitlines())
        if classes != specification.published_labels:
            raise RuntimeError(f'Unexpected {specification.name} label table')
        self._labels = class_identifiers(specification)

        configuration_path = assets / specification.configuration
        configuration = yaml.safe_load(configuration_path.read_text(encoding='utf-8'))
        variant = configuration['model_variants'][specification.variant]
        backbone = {**variant['PResNet'], 'pretrained': False}
        checkpoint_asset = specification.assets[specification.checkpoint]
        with verified_checkpoint(assets / specification.checkpoint, checkpoint_asset) as stream:
            checkpoint = torch.load(stream, map_location='cpu', weights_only=True)
        state = checkpoint['ema']['module'] if 'ema' in checkpoint else checkpoint['model']
        # Published class counts disagree with the heads, so the verified weights decide.
        logit_count = state['decoder.enc_score_head.bias'].numel()
        if logit_count != max(self._labels) + 1:
            raise RuntimeError(f'{specification.name} classifier dimensions disagree with the published category IDs')
        upstream_configuration = production._upstream_config(
            repo_root / production.ASSET_DIRECTORY / production.SOURCE_ARCHIVE)
        built = upstream_configuration(
            str(configuration_path),
            num_classes=logit_count,
            PResNet=backbone,
            HybridEncoder=variant['HybridEncoder'],
            RTDETRTransformerv2=variant['RTDETRTransformerv2'],
        )
        if built.postprocessor.num_classes != logit_count or built.postprocessor.remap_mscoco_category:
            raise RuntimeError(f'Unexpected {specification.name} classifier dimensions or ID remapping')
        built.model.load_state_dict(state, strict=True)
        self._model = built.model.deploy().to(self._device).eval()
        self._postprocessor = built.postprocessor.deploy().to(self._device)
        self._resize = Resize(tuple(configuration['eval_spatial_size']))
        self._transform = Compose([self._resize, ToTensor()])
        self.provenance = {
            'model': specification.model,
            'model_revision': checkpoint_asset.revision,
            'checkpoint_sha256': checkpoint_asset.sha256,
            'checkpoint_parameters': 'ema.module' if 'ema' in checkpoint else 'model',
            'architecture_configuration':
                f'{_ARCHITECTURE.repository}/{_ARCHITECTURE.remote_path}#{specification.variant}',
            'rtdetr_revision': production.UPSTREAM_REVISION,
            'annotation_revision': specification.annotation_revision,
            'class_ids': self._labels.copy(),
            'classifier_logits': logit_count,
            'device': str(self._device),
            'gpu_name': torch.cuda.get_device_name(self._device) if self._device.type == 'cuda' else None,
            'torch': str(torch.__version__),
            'cuda': torch.version.cuda if self._device.type == 'cuda' else None,
            'input_size': configuration['eval_spatial_size'],
        }


def create_from_specification(specification: CheckpointSpecification, repo_root: Path, device: str) -> RTDETRv2Detector:
    assets = repo_root / specification.directory
    for name, asset in specification.assets.items():
        # The constructor verifies and loads the checkpoint from the same in-memory bytes.
        if name != specification.checkpoint and not production.matches_sha256(assets / name, asset.sha256):
            raise RuntimeError(f'{specification.name} asset missing or changed: {name}. Run {SETUP_COMMAND}.')
    source_archive = repo_root / production.ASSET_DIRECTORY / production.SOURCE_ARCHIVE
    if not production.matches_sha256(source_archive, production.SOURCE_ARCHIVE_HASH):
        raise RuntimeError('RT-DETRv2 source archive is missing or changed. Run scripts/setup-uvh26.py.')
    return RTDETRv2Detector(specification, repo_root, device)


def create_uvh26_x(repo_root: Path, device: str) -> RTDETRv2Detector:
    return create_from_specification(UVH26_X, repo_root, device)


def create_bmd45_x(repo_root: Path, device: str) -> RTDETRv2Detector:
    return create_from_specification(BMD45_X, repo_root, device)
