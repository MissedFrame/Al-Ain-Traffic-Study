"""Cross-validate a logistic-regression head on cached crop embeddings and write its out-of-fold predictions."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from classifier_benchmark import contract  # noqa: E402
from classifier_benchmark.crop_classifiers import CHECKPOINTS, DINOV2  # noqa: E402
from classifier_benchmark.linear_probe import (  # noqa: E402
    LabelledSource,
    collect_labelled_views,
    cross_validate,
    load_embeddings,
    probe_predictions,
)
from dataset_tools.capture_classes import load_capture_taxonomy  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset', type=Path, action='append', required=True,
                        help='Benchmark dataset directory; repeat for more than one site')
    parser.add_argument('--labels', type=Path, action='append', required=True,
                        help='Label sheet of the dataset in the same position; one per --dataset')
    parser.add_argument('--embeddings', choices=tuple(CHECKPOINTS), default=DINOV2.name,
                        help='Cached embeddings to train on (default: %(default)s)')
    parser.add_argument('--folds', type=int, default=5, help='Folds of the grouped cross-validation (default: %(default)s)')
    parser.add_argument('--leave-one-dataset-out', action='store_true',
                        help='Hold out one whole dataset per fold; needs at least two datasets')
    parser.add_argument('--minimum-tracks-per-class', type=int, default=3,
                        help='A class with fewer labelled tracks is reported and not trained (default: %(default)s)')
    parser.add_argument('--inverse-regularisation', type=float, default=1.0,
                        help='Logistic-regression C; smaller regularises more (default: %(default)s)')
    parser.add_argument('--seed', type=int, default=0)
    parser.add_argument('--run-id', help='Name of the predictions files (default: <embeddings>-linear-probe, '
                                         'with -leave-one-dataset-out appended in that mode)')
    arguments = parser.parse_args()
    if len(arguments.dataset) != len(arguments.labels):
        parser.error('Give exactly one --labels for every --dataset')

    taxonomy = load_capture_taxonomy()
    label_space = [item['code'] for item in taxonomy['classes']]
    sources = []
    for dataset_directory, labels_path in zip(arguments.dataset, arguments.labels, strict=True):
        manifest = contract.load_manifest(dataset_directory)
        sources.append(LabelledSource(manifest=manifest, table=load_embeddings(dataset_directory, arguments.embeddings, manifest),
                                      labels=contract.load_labels(labels_path, manifest, taxonomy)))
    run_id = arguments.run_id or (f'{arguments.embeddings}-linear-probe'
                                  + ('-leave-one-dataset-out' if arguments.leave_one_dataset_out else ''))
    try:
        views, coverage = collect_labelled_views(sources)
        print(json.dumps({'label_coverage': coverage}, indent=1), flush=True)
        outcome = cross_validate(views, label_space, folds=arguments.folds, seed=arguments.seed,
                                 minimum_tracks_per_class=arguments.minimum_tracks_per_class,
                                 inverse_regularisation=arguments.inverse_regularisation,
                                 leave_one_dataset_out=arguments.leave_one_dataset_out)
    except ValueError as error:
        parser.exit(1, f'Nothing was trained: {error}\n')

    written = []
    for dataset_directory, labels_path, source in zip(arguments.dataset, arguments.labels, sources, strict=True):
        model = {'method': 'logistic_regression_on_frozen_embeddings', 'embeddings': source.table.provenance,
                 'score_kind': 'out_of_fold_softmax_probability_over_trained_classes', 'taxonomy_version': taxonomy['version'],
                 'labels': labels_path.name, 'cross_validation': outcome.report}
        predictions = probe_predictions(source.manifest, views, outcome, run_id=run_id, label_space=label_space, model=model)
        path = contract.write_predictions(dataset_directory, predictions, source.manifest)
        contract.load_predictions(path, source.manifest)
        written.append(str(path))
    print(json.dumps({'predictions': written, 'report': outcome.report}, indent=1))


if __name__ == '__main__':
    main()
