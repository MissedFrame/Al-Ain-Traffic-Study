"""Read the trained head that names a vehicle's capture class from its SigLIP 2 picture embedding.

The head is a multinomial logistic regression fitted on labelled tracks. Its description is a JSON file that
pins the weights beside it, the frozen model whose embeddings it reads, and what it was fitted on.
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from dataset_tools.validation import file_sha256, strict_json_object

DEFAULT_HEAD = Path(__file__).resolve().parents[1] / 'config/classification/zero-shot-head-v1-draft.json'
HEAD_SCHEMA_VERSION = 1
# Tracks the labeller marked as showing no vehicle are fitted as a class of their own, so that the head does not
# have to explain scenery with a vehicle class. Whether a track shows a vehicle stays the zero-shot rule's decision.
NOT_A_VEHICLE = 'NOT_A_VEHICLE'
METHOD = 'multinomial_logistic_regression'
WEIGHT_TENSORS = ('weights', 'bias')
_FIELDS = frozenset({'schema_version', 'version', 'taxonomy_version', 'checkpoint', 'embedding', 'method', 'classes',
                     'weights_file', 'weights_sha256', 'zero_shot_weight', 'training'})


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def checkpoint_binding(checkpoint: Any) -> dict[str, str]:
    """What ties a head to the one frozen model whose embeddings it was fitted on."""
    provenance = checkpoint.provenance()
    return {name: provenance[name] for name in ('repository', 'revision', 'weights_sha256')}


def embedding_kind(checkpoint: Any) -> str:
    return f'l2_normalised_{checkpoint.embedding}'


def load_head(path: Path, taxonomy: dict[str, Any], checkpoint: Any) -> dict[str, Any]:
    """Read a head description once it names the given model and its weights file matches the pinned SHA-256."""
    path = Path(path)
    document = strict_json_object(path)
    _require(set(document) == _FIELDS, 'A head description holds exactly the documented fields')
    _require(document['schema_version'] == HEAD_SCHEMA_VERSION, 'Unsupported head schema_version')
    _require(isinstance(document['version'], str) and document['version'] != '', 'A head needs a version')
    _require(document['taxonomy_version'] == taxonomy['version'], 'The head was fitted for a different taxonomy')
    _require(document['checkpoint'] == checkpoint_binding(checkpoint), 'The head was fitted on the embeddings of a different model')
    _require(document['embedding'] == embedding_kind(checkpoint) and document['method'] == METHOD,
             'The head reads another embedding or is not a logistic regression')
    classes = document['classes']
    known = {item['code'] for item in taxonomy['classes']} | {NOT_A_VEHICLE}
    _require(isinstance(classes, list) and len(classes) >= 2 and len(set(classes)) == len(classes) and set(classes) <= known,
             'A head needs at least two distinct classes, each a capture class or the no-vehicle class')
    weight = document['zero_shot_weight']
    _require(type(weight) in (int, float) and math.isfinite(weight) and weight >= 0,
             'zero_shot_weight must be a number that is not negative')
    _require(isinstance(document['training'], dict) and len(document['training']) > 0, 'A head records what it was fitted on')
    weights_file = document['weights_file']
    _require(isinstance(weights_file, str) and Path(weights_file).name == weights_file and weights_file.endswith('.safetensors'),
             'weights_file must name a safetensors file beside the head description')
    weights_path = path.with_name(weights_file)
    _require(weights_path.is_file() and file_sha256(weights_path) == document['weights_sha256'],
             f'{weights_file} is missing or differs from the pinned SHA-256')
    return {'version': document['version'], 'sha256': file_sha256(path), 'classes': list(classes),
            'weights_path': weights_path, 'weights_sha256': document['weights_sha256'], 'zero_shot_weight': float(weight)}


def read_weights(head: dict[str, Any]) -> tuple[Any, Any]:
    """Return the weight matrix, one row per class, and the bias of a loaded head as float32 tensors."""
    import torch
    from safetensors.torch import load_file

    tensors = load_file(str(head['weights_path']))
    _require(set(tensors) == set(WEIGHT_TENSORS), 'The head weights file holds exactly a weight matrix and a bias')
    weights, bias = (tensors[name] for name in WEIGHT_TENSORS)
    _require(weights.dtype == bias.dtype == torch.float32 and weights.ndim == 2
             and tuple(bias.shape) == (len(head['classes']),) and weights.shape[0] == len(head['classes']),
             'The head weights do not hold one float32 row and one bias per class')
    _require(bool(torch.isfinite(weights).all()) and bool(torch.isfinite(bias).all()), 'The head weights are not finite')
    return weights, bias


def log_probabilities(image_embeddings: Any, weights: Any, bias: Any) -> Any:
    """The head's log probability of every class for each normalised picture embedding, as the fitted regression gives it."""
    import torch

    return torch.log_softmax(image_embeddings.float() @ weights.T + bias, dim=-1)
