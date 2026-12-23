"""Run one detection model over a classifier benchmark dataset and store its raw label for each view."""
from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path
import sys
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from classifier_benchmark import contract, detector_run  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset', type=Path, required=True, help='Dataset directory holding manifest.json')
    parser.add_argument('--factory', required=True,
                        help='Detector factory as package.module:function, with the signature of '
                             'study_classification.uvh26_detector:create_detector')
    parser.add_argument('--run-id', required=True, help='Name of the predictions file to write')
    parser.add_argument('--device', choices=('cuda', 'cpu'), default='cuda')
    parser.add_argument('--batch-size', type=int, help='Frames per forward pass; the default follows production')
    arguments = parser.parse_args()
    if arguments.batch_size is not None and arguments.batch_size < 1:
        parser.error('--batch-size must be at least 1')

    def progress(frames: int, total: int) -> None:
        nonlocal reported
        if frames - reported >= 500 or frames == total:
            reported = frames
            print(f'  {frames:,} of {total:,} frames in {perf_counter() - started:.0f} s', flush=True)

    reported = 0
    started = perf_counter()
    dataset_directory = arguments.dataset.resolve()
    predictions = detector_run.run_detector(
        dataset_directory, factory=arguments.factory, run_id=arguments.run_id, device=arguments.device,
        batch_size=arguments.batch_size, progress=progress)
    run = predictions['model']['run']
    labels = Counter(entry['label'] for entries in predictions['tracks'].values() for entry in entries)
    print(f"Wrote {dataset_directory / contract.PREDICTIONS_DIRECTORY / (arguments.run_id + '.json')} "
          f"in {perf_counter() - started:.0f} s.", flush=True)
    print(f"{run['views_with_prediction']:,} of {run['views']:,} views got a detection; "
          f"{sum(not entries for entries in predictions['tracks'].values()):,} of {len(predictions['tracks']):,} "
          'tracks got none.', flush=True)
    print(f'Raw labels: {dict(labels.most_common())}', flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
