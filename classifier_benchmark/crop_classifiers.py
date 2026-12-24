"""Classify saved track crops directly in capture classes.

Two frozen models read the crops of a benchmark dataset: SigLIP 2 scores each
crop against text prompts with no training, and DINOv2 turns each crop into an
embedding for a trained linear head. The SigLIP 2 scorer is the product's own.
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence
import hashlib
from io import BytesIO
from pathlib import Path
import time
from typing import Any

from dataset_tools.paths import safe_file
from study_classification.zero_shot_scorer import PREPROCESSOR, ROOT, SIGLIP2, WEIGHTS, Checkpoint, CropEncoder, class_scores

STORED_SCORE_DIGITS = 6

DINOV2 = Checkpoint(
    name='dinov2-small',
    repository='facebook/dinov2-small',
    revision='ed25f3a31f01632728cabb09d1542f84ab7b0056',
    license='Apache-2.0',
    input_side=224,
    embedding='class_token_concatenated_with_mean_patch_token',
    files={
        WEIGHTS: 'ae1e99fcefd534ed978cdeb8326f08030c96e28b7a81ffcbc98a857c84d14be1',
        'config.json': '1809f83e3bdb1609a501a610ad4a742f4fd8ae44d72ca4aa0df52d1f2ac8628d',
        PREPROCESSOR: '14e780d86fa1861f8751f868d7f45425b5feb55c38ca26f152ca5097ab30f828',
    },
)
CHECKPOINTS = {checkpoint.name: checkpoint for checkpoint in (SIGLIP2, DINOV2)}


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def stored_score(score: float) -> float:
    # The models compute in float32, so digits past the sixth are noise that makes a large run a fifth bigger.
    return float(f'{min(1.0, max(0.0, score)):.{STORED_SCORE_DIGITS}g}')


def view_prediction(view_id: str, scores: dict[str, float]) -> dict[str, Any]:
    """Name the best class of one view; on a tie the class listed first in the label space wins."""
    label = max(scores, key=scores.__getitem__)
    stored = {code: stored_score(score) for code, score in scores.items()}
    return {'view_id': view_id, 'label': label, 'score': stored[label], 'scores': stored}


def manifest_views(manifest: dict[str, Any]) -> list[tuple[str, str, str]]:
    return [(track['track_id'], view['view_id'], view['crop']) for track in manifest['tracks'] for view in track['views']]


def read_crop(dataset_directory: Path, relative: str) -> tuple[Any, str]:
    """Decode one crop and return it with the SHA-256 of the file it came from."""
    from PIL import Image

    content = safe_file(Path(dataset_directory), relative).read_bytes()
    with Image.open(BytesIO(content), formats=['JPEG', 'PNG']) as native:
        return native.convert('RGB'), hashlib.sha256(content).hexdigest()


def _batches(items: Sequence[Any], size: int) -> Iterable[Sequence[Any]]:
    for start in range(0, len(items), size):
        yield items[start:start + size]


def encode_crops(dataset_directory: Path, manifest: dict[str, Any], encoder: Any, *, batch_size: int) -> dict[str, Any]:
    """Run every crop of the manifest through an encoder, one output row per view in manifest order."""
    _require(isinstance(batch_size, int) and batch_size >= 1, 'batch_size must be a positive integer')
    views = manifest_views(manifest)
    rows: list[Any] = []
    crop_hashes: list[str] = []
    started = time.perf_counter()
    for batch in _batches(views, batch_size):
        images = []
        for _, _, relative in batch:
            image, crop_hash = read_crop(dataset_directory, relative)
            images.append(image)
            crop_hashes.append(crop_hash)
        rows.extend(encoder.encode(images))
    elapsed = time.perf_counter() - started
    _require(len(rows) == len(views), 'The encoder did not return one row per crop')
    return {'views': [(track_id, view_id) for track_id, view_id, _ in views], 'rows': rows, 'crop_sha256': crop_hashes,
            'measurement': {'crops': len(views), 'batch_size': batch_size, 'seconds_per_crop': elapsed / len(views),
                            'timing_scope': 'crop_decoding_preprocessing_and_inference_after_model_load'}}


def zero_shot_predictions(manifest: dict[str, Any], *, run_id: str, label_space: Sequence[str], views: Sequence[tuple[str, str]],
                          prompt_logits: Sequence[Sequence[float]], prompt_classes: Sequence[str],
                          model: dict[str, Any]) -> dict[str, Any]:
    tracks: dict[str, list[dict[str, Any]]] = {}
    for (track_id, view_id), logits in zip(views, prompt_logits, strict=True):
        tracks.setdefault(track_id, []).append(view_prediction(view_id, class_scores(logits, prompt_classes, label_space)))
    return {'schema_version': 1, 'dataset_id': manifest['dataset_id'], 'run_id': run_id, 'model': model,
            'label_space': list(label_space), 'tracks': tracks}


class DinoEmbedder(CropEncoder):
    """DINOv2 features as its own linear classifier reads them: the class token beside the mean patch token."""

    def __init__(self, *, device: str, root: Path = ROOT):
        from transformers import Dinov2Model

        super().__init__(DINOV2, device=device, root=root)
        self.model = Dinov2Model.from_pretrained(str(self.directory), local_files_only=True, trust_remote_code=False,
                                                 use_safetensors=True).to(self.device).eval()
        self.warm_up()

    def embed(self, pixels: Any) -> Any:
        tokens = self.model(pixel_values=pixels).last_hidden_state
        return self.torch.cat([tokens[:, 0], tokens[:, 1:].mean(dim=1)], dim=1)


class SiglipEmbedder(CropEncoder):
    """The SigLIP 2 image tower alone, for a linear head on its embeddings."""

    def __init__(self, *, device: str, root: Path = ROOT):
        from transformers import SiglipVisionModel

        super().__init__(SIGLIP2, device=device, root=root)
        self.vision = SiglipVisionModel.from_pretrained(str(self.directory), local_files_only=True, trust_remote_code=False,
                                                        use_safetensors=True).to(self.device).eval()
        self.warm_up()

    def embed(self, pixels: Any) -> Any:
        return self.vision(pixel_values=pixels).pooler_output


def create_embedder(name: str, *, device: str, root: Path = ROOT) -> CropEncoder:
    embedders = {DINOV2.name: DinoEmbedder, SIGLIP2.name: SiglipEmbedder}
    _require(name in embedders, f'Unknown embedding model {name!r}; choose one of {", ".join(embedders)}')
    return embedders[name](device=device, root=root)
