"""Cache one frozen-backbone embedding per crop of a benchmark dataset for the linear probe."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

import numpy

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from classifier_benchmark import contract  # noqa: E402
from classifier_benchmark.crop_classifiers import CHECKPOINTS, DINOV2, create_embedder, encode_crops  # noqa: E402
from classifier_benchmark.linear_probe import embeddings_path, load_embeddings, save_embeddings  # noqa: E402


def cached(dataset_directory: Path, model_name: str, manifest: dict, provenance: dict) -> bool:
    """Tell whether the stored embeddings came from this checkpoint and from the crops as they are now."""
    try:
        return load_embeddings(dataset_directory, model_name, manifest).provenance.get('checkpoint') == provenance
    except ValueError:
        return False


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset', type=Path, required=True, help='Benchmark dataset directory holding manifest.json and crops')
    parser.add_argument('--model', choices=tuple(CHECKPOINTS), default=DINOV2.name, help='Backbone (default: %(default)s)')
    parser.add_argument('--device', choices=('cuda', 'cpu'), default='cuda')
    parser.add_argument('--batch-size', type=int, default=32, help='Crops per forward pass (default: %(default)s)')
    parser.add_argument('--force', action='store_true', help='Embed again even when the cache matches the crops')
    arguments = parser.parse_args()

    manifest = contract.load_manifest(arguments.dataset)
    checkpoint = CHECKPOINTS[arguments.model]
    path = embeddings_path(arguments.dataset, checkpoint.name)
    if not arguments.force and cached(arguments.dataset, checkpoint.name, manifest, checkpoint.provenance()):
        print(json.dumps({'embeddings': str(path), 'reused': True}, indent=1))
        return
    embedder = create_embedder(checkpoint.name, device=arguments.device)
    encoded = encode_crops(arguments.dataset, manifest, embedder, batch_size=arguments.batch_size)
    embeddings = numpy.stack(encoded['rows'])
    provenance = {'checkpoint': checkpoint.provenance(), 'embedding': checkpoint.embedding, 'dataset_id': manifest['dataset_id'],
                  'runtime': embedder.runtime(), 'measurement': encoded['measurement']}
    save_embeddings(arguments.dataset, checkpoint.name, views=encoded['views'], embeddings=embeddings,
                    crop_sha256=encoded['crop_sha256'], provenance=provenance)
    print(json.dumps({'embeddings': str(path), 'reused': False, 'views': embeddings.shape[0], 'dimensions': embeddings.shape[1],
                      'runtime': provenance['runtime'], 'measurement': provenance['measurement']}, indent=1))


if __name__ == '__main__':
    main()
