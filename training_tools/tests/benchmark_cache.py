"""Paired decoded-frame reuse: identical crops, bounded RAM, no model fitting."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import statistics
import tempfile
import time

from training_tools.data import GroupCropDataset, Preprocessing
from training_tools.gates import prepare_training
from training_tools.models import configure_cpu
from training_tools.tests.fixtures import make_video_fixture


def run():
    configure_cpu(threads=2, seed=42)
    results = []
    expected_hash = None
    with tempfile.TemporaryDirectory(prefix='cache-benchmark-test-only-') as directory:
        root = Path(directory) / 'dataset'
        make_video_fixture(root)
        plan = prepare_training(root)
        if not plan['valid']:
            raise AssertionError(plan)
        for capacity in (0, 64 * 1024 * 1024):
            samples = []
            stats = []
            for repetition in range(3):
                dataset = GroupCropDataset(root, plan['rows_validation'], plan['assets'],
                    Preprocessing(input_size=224, frame_cache_bytes=capacity), training=False)
                digest = hashlib.sha256()
                start = time.perf_counter()
                for _ in range(20):
                    for index in range(len(dataset)):
                        tensor, label, group = dataset[index]
                        digest.update(tensor.numpy().tobytes())
                        digest.update(f'{label}:{group}'.encode())
                samples.append(time.perf_counter() - start)
                actual = digest.hexdigest()
                if expected_hash is None:
                    expected_hash = actual
                if actual != expected_hash:
                    raise AssertionError('Decoded-frame reuse changed output tensors or class/group references')
                if dataset.stats['peak_cache_bytes'] > capacity:
                    raise AssertionError('Frame cache exceeded its configured capacity')
                stats.append(dict(dataset.stats))
                dataset.close()
            results.append({'capacity_bytes': capacity, 'median_seconds': statistics.median(samples),
                'samples_seconds': samples, 'stats': stats, 'output_sha256': expected_hash,
                'full_tensor_and_label_group_output_identical': True})
    return {'scope': 'repeated tiny MJPG validation decode/preprocessing only; not training or live FPS',
        'synthetic_only': True, 'passes': 20, 'views_per_pass': 8,
        'source_assets': 4, 'source_dimensions': [96, 64], 'model_input_size': 224, 'results': results}


if __name__ == '__main__':
    print(json.dumps(run(), sort_keys=True, indent=2))
