"""Score vehicle crops against text descriptions with a frozen SigLIP 2 model.

The model answers each crop and description pair as its own yes-or-no
question, so a crop of road surface can score low for every class.
"""
from __future__ import annotations

from collections.abc import Hashable, Mapping, Sequence
from dataclasses import dataclass
import math
from pathlib import Path
from typing import Any

from dataset_tools.validation import file_sha256, strict_json_object

from .zero_shot_head import log_probabilities, read_weights

ROOT = Path(__file__).resolve().parents[1]
ASSET_DIRECTORY = Path('.toolchain/crop-classifiers')
DEFAULT_PROMPTS = ROOT / 'config/classification/zero-shot-prompts-v1-draft.json'
DEFAULT_CONTESTS = ROOT / 'config/classification/zero-shot-contests-v1-draft.json'
PROMPTS_SCHEMA_VERSION = 1
CONTESTS_SCHEMA_VERSION = 1
TEXT_BATCH = 64
WEIGHTS = 'model.safetensors'
PREPROCESSOR = 'preprocessor_config.json'
SIGLIP_TEXT_TOKENS = 64
ZERO_SHOT_SCORE_KIND = 'sigmoid_of_mean_prompt_logit_per_class_independent_not_normalised_across_classes'
PREPROCESSING = 'bicubic_letterbox_padded_with_the_normalisation_mean'


@dataclass(frozen=True)
class Checkpoint:
    name: str
    repository: str
    revision: str
    license: str
    input_side: int
    embedding: str
    files: dict[str, str]

    def directory(self, root: Path = ROOT) -> Path:
        return Path(root) / ASSET_DIRECTORY / self.name

    def provenance(self) -> dict[str, Any]:
        return {'name': self.name, 'repository': self.repository, 'revision': self.revision, 'license': self.license,
                'weights_sha256': self.files[WEIGHTS], 'weights_format': 'safetensors', 'input_side': self.input_side,
                'preprocessing': PREPROCESSING}


SIGLIP2 = Checkpoint(
    name='siglip2-base-patch16-256',
    repository='google/siglip2-base-patch16-256',
    revision='3f9f96cb90da5dbc758b01813f2f6f1aee24c1ab',
    license='Apache-2.0',
    input_side=256,
    embedding='attention_pooled_image_embedding',
    files={
        WEIGHTS: '6125cacc01fa93bdc98a0c5101cefcd69b2ed1f8ab4f38d86f4ad5984f5dc863',
        'config.json': '7b5aedcb8893e31376e129c1ffd7a5392f1a806dbc793ce53eda220c2ec59edf',
        PREPROCESSOR: 'd14ba2ee3fd816f3de8abaddc31953565128eaf37c73ad4bed32101a98465aff',
        'tokenizer.json': 'cb9140fae3ac5122c972d37adf83e1248471a38147ad76f8215c8872c6fd8322',
        'tokenizer_config.json': '14afe629fe4959b9e0d51e1852b8d9f7ad074f90a1a7125a4fcdd17f06e78fc8',
        'special_tokens_map.json': 'baec30ea10906f16adb8c18af7a34023002c1746542612b8b41c9f09e1351351',
    },
)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def verify_checkpoint(checkpoint: Checkpoint, root: Path = ROOT) -> Path:
    """Return the checkpoint directory once it holds exactly the pinned files."""
    directory = checkpoint.directory(root)
    _require(directory.is_dir(), f'{checkpoint.name} is not installed; run scripts/setup-crop-classifiers.py')
    unexpected = sorted({path.name for path in directory.iterdir()} - checkpoint.files.keys())
    _require(not unexpected, f'{checkpoint.name} holds files outside the pinned snapshot: {", ".join(unexpected)}')
    for name, expected_hash in checkpoint.files.items():
        path = directory / name
        _require(path.is_file() and file_sha256(path) == expected_hash,
                 f'{checkpoint.name}/{name} is missing or differs from the pinned SHA-256')
    return directory


def _texts(value: Any, name: str, minimum: int) -> list[str]:
    _require(isinstance(value, list) and len(value) >= minimum
             and all(isinstance(text, str) and text.strip() == text and text != '' for text in value)
             and len(set(value)) == len(value), f'{name} must list at least {minimum} distinct non-empty texts')
    # SigLIP 2 was trained on lowercased text, so the file shows exactly what the model reads.
    _require(all(text == text.lower() for text in value), f'{name} must be written in lower case')
    return value


def load_prompts(path: Path, taxonomy: dict[str, Any]) -> dict[str, Any]:
    """Read a prompt file that describes every capture class and nothing else."""
    path = Path(path)
    document = strict_json_object(path)
    _require(document.get('schema_version') == PROMPTS_SCHEMA_VERSION, 'Unsupported prompts schema_version')
    _require(isinstance(document.get('version'), str) and document['version'] != '', 'Prompts need a version')
    _require(document.get('taxonomy_version') == taxonomy['version'], 'Prompts were written for a different taxonomy')
    templates = _texts(document.get('templates'), 'templates', 1)
    _require(all(template.count('{}') == 1 for template in templates), 'Every template needs exactly one {} placeholder')
    capture_codes = [item['code'] for item in taxonomy['classes']]
    descriptions = document.get('classes')
    _require(isinstance(descriptions, dict) and set(descriptions) == set(capture_codes),
             'Prompts must describe every capture class and no other')
    seen: dict[str, str] = {}
    for code in capture_codes:
        for description in _texts(descriptions[code], f'{code} descriptions', 2):
            _require(description not in seen, f'{code} and {seen.get(description)} share a description')
            seen[description] = code
    return {'version': document['version'], 'sha256': file_sha256(path), 'templates': templates,
            'classes': {code: [template.format(description) for description in descriptions[code] for template in templates]
                        for code in capture_codes}}


def load_contests(path: Path, taxonomy: dict[str, Any]) -> dict[str, Any]:
    """Read the background descriptions and the truck-type answers, each already filled into every template."""
    path = Path(path)
    document = strict_json_object(path)
    _require(document.get('schema_version') == CONTESTS_SCHEMA_VERSION, 'Unsupported contests schema_version')
    _require(isinstance(document.get('version'), str) and document['version'] != '', 'Contests need a version')
    _require(document.get('taxonomy_version') == taxonomy['version'], 'Contests were written for a different taxonomy')
    templates = _texts(document.get('templates'), 'templates', 1)
    _require(all(template.count('{}') == 1 for template in templates), 'Every template needs exactly one {} placeholder')
    capture_codes = [item['code'] for item in taxonomy['classes']]
    answers = document.get('truck_type')
    _require(isinstance(answers, dict) and len(answers) >= 2 and set(answers) <= set(capture_codes),
             'The truck-type contest needs at least two answers, each a capture class')
    seen = dict.fromkeys(_texts(document.get('background'), 'background descriptions', 2), 'background')
    for answer, descriptions in answers.items():
        for description in _texts(descriptions, f'{answer} descriptions', 2):
            _require(description not in seen, f'{answer} and {seen.get(description)} share a description')
            seen[description] = answer

    def filled(descriptions: list[str]) -> list[str]:
        return [template.format(description) for description in descriptions for template in templates]

    return {'version': document['version'], 'sha256': file_sha256(path), 'templates': templates,
            'background': filled(document['background']),
            'truck_type': {answer: filled(descriptions) for answer, descriptions in answers.items()}}


def _sigmoid(logit: float) -> float:
    if logit >= 0:
        return 1 / (1 + math.exp(-logit))
    exponential = math.exp(logit)
    return exponential / (1 + exponential)


def class_logits(prompt_logits: Sequence[float], prompt_classes: Sequence[str], label_space: Sequence[str]) -> dict[str, float]:
    """Average one crop's pairwise prompt logits per class, in the order of the label space."""
    _require(len(prompt_logits) == len(prompt_classes) and set(prompt_classes) == set(label_space),
             'Every class needs at least one prompt logit and every logit a class')
    totals = {label: [0.0, 0] for label in label_space}
    for logit, label in zip(prompt_logits, prompt_classes, strict=True):
        logit = float(logit)
        _require(math.isfinite(logit), 'The model returned a prompt logit that is not finite')
        totals[label][0] += logit
        totals[label][1] += 1
    return {label: total / count for label, (total, count) in totals.items()}


def class_scores(prompt_logits: Sequence[float], prompt_classes: Sequence[str], label_space: Sequence[str]) -> dict[str, float]:
    """Turn one crop's pairwise prompt logits into one independent match probability per class.

    SigLIP learns each image and text pair as its own yes-or-no question, so the
    probability of a class is the sigmoid of its logit and the classes do not
    share a total of one. A softmax would hide a crop that matches no class.
    """
    return {label: _sigmoid(logit) for label, logit in class_logits(prompt_logits, prompt_classes, label_space).items()}


def letterbox(image: Any, side: int, fill: tuple[int, int, int]) -> Any:
    """Fit the whole crop into a square without changing the proportions of the vehicle."""
    from PIL import Image, ImageOps

    return ImageOps.pad(image, (side, side), method=Image.Resampling.BICUBIC, color=fill)


class CropEncoder:
    """A frozen vision model on one device that reads letterboxed crops in batches.

    Torch, NumPy and Transformers load here and not at import time, so that the
    setup script and the unit tests can import this module without them.
    """

    def __init__(self, checkpoint: Checkpoint, *, device: str, root: Path = ROOT):
        import numpy
        import torch

        _require(device in ('cuda', 'cpu'), 'device must be cuda or cpu')
        _require(device == 'cpu' or torch.cuda.is_available(), 'CUDA was requested but is not available')
        self.numpy = numpy
        self.torch = torch
        self.checkpoint = checkpoint
        self.directory = verify_checkpoint(checkpoint, root)
        self.device = torch.device(device)
        preprocessing = strict_json_object(self.directory / PREPROCESSOR)
        self.fill = tuple(round(255 * channel) for channel in preprocessing['image_mean'])
        self.mean = torch.tensor(preprocessing['image_mean'], device=self.device).view(1, 3, 1, 1)
        self.deviation = torch.tensor(preprocessing['image_std'], device=self.device).view(1, 3, 1, 1)
        if self.device.type == 'cuda':
            torch.cuda.reset_peak_memory_stats(self.device)

    def pixels(self, images: Sequence[Any]) -> Any:
        side = self.checkpoint.input_side
        stacked = self.numpy.stack([self.numpy.asarray(letterbox(image, side, self.fill)) for image in images])
        batch = self.torch.from_numpy(stacked).to(self.device).permute(0, 3, 1, 2).float() / 255
        return (batch - self.mean) / self.deviation

    def embed(self, pixels: Any) -> Any:
        raise NotImplementedError

    def encode(self, images: Sequence[Any]) -> list[Any]:
        with self.torch.inference_mode():
            return list(self.embed(self.pixels(images)).float().cpu().numpy())

    def warm_up(self) -> None:
        from PIL import Image

        self.encode([Image.new('RGB', (self.checkpoint.input_side, self.checkpoint.input_side))])

    def runtime(self) -> dict[str, Any]:
        on_gpu = self.device.type == 'cuda'
        return {'engine': 'transformers', 'torch': self.torch.__version__, 'device': self.device.type, 'precision': 'float32',
                'gpu': self.torch.cuda.get_device_name(self.device) if on_gpu else None,
                'peak_gpu_memory_allocated_bytes': self.torch.cuda.max_memory_allocated(self.device) if on_gpu else None,
                'peak_gpu_memory_reserved_bytes': self.torch.cuda.max_memory_reserved(self.device) if on_gpu else None}


class SiglipZeroShotScorer(CropEncoder):
    """Score each crop against every prompt and return the pairwise logits.

    The text tower holds three quarters of the weights and is needed once, so it
    encodes the prompts on the CPU and only the image tower moves to the device.
    A row holds the class prompts first, as prompt_classes names them, and then
    the further prompts, as further_labels names them. With a trained head it ends
    with the head's log probability of every class head_classes names.
    """

    def __init__(self, prompts: dict[str, list[str]], *, device: str, root: Path = ROOT,
                 further_prompts: Mapping[Hashable, Sequence[str]] | None = None, head: dict[str, Any] | None = None):
        from transformers import AutoTokenizer, SiglipModel

        super().__init__(SIGLIP2, device=device, root=root)
        torch = self.torch
        further_prompts = further_prompts or {}
        self.prompt_classes = [code for code, texts in prompts.items() for _ in texts]
        self.further_labels = [label for label, texts in further_prompts.items() for _ in texts]
        texts = [text.lower() for group in (prompts, further_prompts) for group_texts in group.values() for text in group_texts]
        tokenizer = AutoTokenizer.from_pretrained(str(self.directory), local_files_only=True, trust_remote_code=False)
        too_long = [text for text, tokens in zip(texts, tokenizer(texts)['input_ids'], strict=True)
                    if len(tokens) > SIGLIP_TEXT_TOKENS]
        _require(not too_long, f'Prompts longer than the {SIGLIP_TEXT_TOKENS} tokens SigLIP 2 reads: {too_long}')
        # The text tower pools the last position, so every prompt is padded to the trained length.
        token_ids = tokenizer(texts, padding='max_length', max_length=SIGLIP_TEXT_TOKENS, return_tensors='pt')['input_ids']
        model = SiglipModel.from_pretrained(str(self.directory), local_files_only=True, trust_remote_code=False,
                                            use_safetensors=True).eval()
        with torch.inference_mode():
            text_features = torch.cat([model.get_text_features(input_ids=token_ids[start:start + TEXT_BATCH])
                                       for start in range(0, len(texts), TEXT_BATCH)])
            text_embeddings = torch.nn.functional.normalize(text_features, dim=-1)
        self.text_embeddings = text_embeddings.to(self.device)
        self.logit_scale = model.logit_scale.detach().exp().to(self.device)
        self.logit_bias = model.logit_bias.detach().to(self.device)
        self.vision = model.vision_model.to(self.device)
        self.head_classes: list[str] = []
        self.head_weights = self.head_bias = None
        if head is not None:
            weights, bias = read_weights(head)
            _require(weights.shape[1] == text_embeddings.shape[1], 'The head was fitted on embeddings of another size')
            self.head_classes = list(head['classes'])
            self.head_weights, self.head_bias = weights.to(self.device), bias.to(self.device)
        self.warm_up()

    def image_embeddings(self, pixels: Any) -> Any:
        return self.torch.nn.functional.normalize(self.vision(pixel_values=pixels).pooler_output, dim=-1)

    def embed(self, pixels: Any) -> Any:
        image_embeddings = self.image_embeddings(pixels)
        prompt_logits = image_embeddings @ self.text_embeddings.T * self.logit_scale + self.logit_bias
        if self.head_weights is None:
            return prompt_logits
        return self.torch.cat([prompt_logits.float(), log_probabilities(image_embeddings, self.head_weights, self.head_bias)],
                              dim=-1)
