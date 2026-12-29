"""Fit the trained head of the zero-shot classifier on labelled benchmark datasets and write it as a new head file.

Run it in the crop-classifier environment that scripts/setup-crop-classifiers.py installs. The head is written
under a new name; the classifier keeps reading the head config/classification names until that file is replaced.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import numpy  # noqa: E402
import sklearn  # noqa: E402

from classifier_benchmark import zero_shot_head_training as training  # noqa: E402
from dataset_tools.capture_classes import load_capture_taxonomy  # noqa: E402
from study_classification import zero_shot_policy  # noqa: E402
from study_classification.recording_zero_shot import create_scorer  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset', type=Path, action='append', required=True,
                        help='Benchmark dataset directory built with the recording stage one; repeat for every site')
    parser.add_argument('--labels', type=Path, action='append', required=True,
                        help='Label sheet of the dataset in the same position; one per --dataset')
    parser.add_argument('--output', type=Path, required=True, help='New head description (.json); its weights are written beside it')
    parser.add_argument('--version', required=True, help='Version the classification receipt records for this head')
    parser.add_argument('--inverse-regularisation', type=float, default=10.0,
                        help='Logistic-regression C; smaller regularises more (default: %(default)s)')
    parser.add_argument('--zero-shot-weight', type=float, default=1.0,
                        help='Weight of the zero-shot class share beside the head when a track is decided (default: %(default)s)')
    parser.add_argument('--device', choices=('cuda', 'cpu'), default='cuda')
    arguments = parser.parse_args()
    if len(arguments.dataset) != len(arguments.labels):
        parser.error('Give exactly one --labels for every --dataset')

    taxonomy = load_capture_taxonomy()
    scorer = create_scorer(ROOT, arguments.device)
    sources = []
    for dataset_directory, labels_path in zip(arguments.dataset, arguments.labels, strict=True):
        sources.append(training.embed_labelled_views(dataset_directory, labels_path, scorer, ROOT, taxonomy))
        print(json.dumps(sources[-1].provenance, ensure_ascii=False), flush=True)
    if len({source.dataset_id for source in sources}) != len(sources):
        parser.error('A dataset was given twice')
    classes, weights, bias = training.fit_head(numpy.concatenate([source.embeddings for source in sources]),
                                               [code for source in sources for code in source.class_codes],
                                               inverse_regularisation=arguments.inverse_regularisation)
    head = training.write_head(
        arguments.output, version=arguments.version, taxonomy=taxonomy, classes=classes, weights=weights, bias=bias,
        zero_shot_weight=arguments.zero_shot_weight,
        training={'inverse_regularisation': arguments.inverse_regularisation, 'class_weighting': 'none',
                  'views': 'the_views_the_recording_classifier_chooses_and_crops',
                  'max_views_per_track': zero_shot_policy.MAX_VIEWS_PER_TRACK, 'crop_margin': zero_shot_policy.CROP_MARGIN,
                  'scikit_learn': sklearn.__version__, 'datasets': [source.provenance for source in sources]})
    print(json.dumps({'head': str(arguments.output), 'weights': str(head['weights_path']), 'weights_sha256': head['weights_sha256'],
                      'classes': head['classes']}, indent=1))


if __name__ == '__main__':
    main()
