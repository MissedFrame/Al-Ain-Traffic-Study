"""Classify every crop of a benchmark dataset in capture classes with SigLIP 2 text prompts, without training."""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from classifier_benchmark import contract  # noqa: E402
from classifier_benchmark.crop_classifiers import encode_crops, zero_shot_predictions  # noqa: E402
from dataset_tools.capture_classes import load_capture_taxonomy  # noqa: E402
from study_classification.zero_shot_scorer import (  # noqa: E402
    DEFAULT_PROMPTS,
    SIGLIP_TEXT_TOKENS,
    ZERO_SHOT_SCORE_KIND,
    SiglipZeroShotScorer,
    load_prompts,
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset', type=Path, required=True, help='Benchmark dataset directory holding manifest.json and crops')
    parser.add_argument('--run-id', default='siglip2-zero-shot', help='Name of the predictions file (default: %(default)s)')
    parser.add_argument('--device', choices=('cuda', 'cpu'), default='cuda')
    parser.add_argument('--prompts', type=Path, default=DEFAULT_PROMPTS, help='Prompt file (default: %(default)s)')
    parser.add_argument('--batch-size', type=int, default=32, help='Crops per forward pass (default: %(default)s)')
    arguments = parser.parse_args()

    manifest = contract.load_manifest(arguments.dataset)
    taxonomy = load_capture_taxonomy()
    label_space = [item['code'] for item in taxonomy['classes']]
    prompts = load_prompts(arguments.prompts, taxonomy)
    scorer = SiglipZeroShotScorer(prompts['classes'], device=arguments.device)
    encoded = encode_crops(arguments.dataset, manifest, scorer, batch_size=arguments.batch_size)
    model = {
        **scorer.checkpoint.provenance(), 'method': 'zero_shot_text_prompts', 'score_kind': ZERO_SHOT_SCORE_KIND,
        'taxonomy_version': taxonomy['version'],
        'prompts': {'version': prompts['version'], 'sha256': prompts['sha256'], 'templates': prompts['templates'],
                    'prompts_per_class': {code: len(texts) for code, texts in prompts['classes'].items()},
                    'text_case': 'lower', 'padded_text_tokens': SIGLIP_TEXT_TOKENS},
        'runtime': scorer.runtime(), 'measurement': encoded['measurement'],
    }
    predictions = zero_shot_predictions(manifest, run_id=arguments.run_id, label_space=label_space, views=encoded['views'],
                                        prompt_logits=encoded['rows'], prompt_classes=scorer.prompt_classes, model=model)
    written = contract.write_predictions(arguments.dataset, predictions, manifest)
    contract.load_predictions(written, manifest)
    labels = Counter(entry['label'] for entries in predictions['tracks'].values() for entry in entries)
    print(json.dumps({'predictions': str(written), 'views_per_label': {code: labels[code] for code in label_space},
                      'runtime': model['runtime'], 'measurement': model['measurement']}, indent=1))


if __name__ == '__main__':
    main()
