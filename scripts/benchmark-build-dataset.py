"""Build a classifier benchmark dataset from one video with the product's stage-1 detector and tracker."""
from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path
import sys
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from classifier_benchmark import contract, extraction  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--video', type=Path, required=True)
    parser.add_argument('--dataset', type=Path, required=True, help='Dataset directory; its name is the default dataset ID')
    parser.add_argument('--dataset-id')
    parser.add_argument('--license', required=True, help='Licence of the source video, for example CC-BY')
    parser.add_argument('--attribution', required=True, help='Credit the source video requires')
    parser.add_argument('--stage-one', choices=sorted(extraction.STAGE_ONE_PROFILES), default=extraction.LIVE_PROFILE,
                        help='live: the camera configuration. recording: the configuration Review Studio uses '
                             'for an imported recording')
    parser.add_argument('--weights', type=Path, help='Detector weights; the default is the model of the chosen profile')
    parser.add_argument('--recording-model-sha256',
                        help='SHA-256 of a locally exported recording model, from the receipt its export wrote')
    parser.add_argument('--reuse-observations', action='store_true',
                        help='Skip stage one and rebuild views and crops from the saved observations')
    arguments = parser.parse_args()

    dataset_directory = arguments.dataset.resolve()
    weights = arguments.weights or ROOT / extraction.STAGE_ONE_PROFILES[arguments.stage_one]['weights']
    for stale in (contract.PREDICTIONS_DIRECTORY, contract.LABELS_DIRECTORY):
        existing = sorted(path.name for path in (dataset_directory / stale).glob('*') if path.is_file())
        if existing:
            print(f'Note: {stale}/ already holds {", ".join(existing)}; they are kept and only stay valid '
                  'if this build reproduces the same manifest.', flush=True)

    def progress(frames: int) -> None:
        if frames % 900 == 0:
            print(f'  stage one: {frames:,} frames in {perf_counter() - started:.0f} s', flush=True)

    started = perf_counter()
    manifest = extraction.build_dataset(
        arguments.video, dataset_directory, weights=weights,
        dataset_id=arguments.dataset_id or dataset_directory.name, source_license=arguments.license,
        source_attribution=arguments.attribution, reuse_observations=arguments.reuse_observations,
        profile=arguments.stage_one, recording_model_sha256=arguments.recording_model_sha256, progress=progress)
    views = [len(track['views']) for track in manifest['tracks']]
    passage = manifest['tracker']['passage_rule']
    print(f"Wrote {dataset_directory / contract.MANIFEST_NAME} in {perf_counter() - started:.0f} s: "
          f"{len(views):,} tracks, {sum(views):,} views and crops.", flush=True)
    print(f"Tracks seen {passage['tracks_seen']:,}, dropped {passage['tracks_dropped']}.", flush=True)
    print(f"Tracker labels: {dict(Counter(track['observed_label'] for track in manifest['tracks']))}", flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
