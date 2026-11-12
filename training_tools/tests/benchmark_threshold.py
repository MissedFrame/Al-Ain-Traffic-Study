"""Paired calibration timing: identical outputs, synthetic scores, no GPU/model."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import random
import statistics
import time

from training_tools.metrics import fit_validation_threshold
from training_tools.tests.reference_metrics_before import fit_validation_threshold as reference


def run():
    results = []
    for group_count in (100, 1000):
        randomizer = random.Random(312 + group_count)
        probabilities = []
        labels = []
        groups = []
        for index in range(group_count):
            raw = [randomizer.random() + .05 for _ in range(4)]
            score = [value / sum(raw) for value in raw]
            probabilities.append(score)
            labels.append(randomizer.randrange(4))
            groups.append(f'synthetic-group-{index}')
        kwargs = dict(max_accepted_error=.8, min_coverage=.1)
        expected = reference(probabilities, labels, groups, **kwargs)
        actual = fit_validation_threshold(probabilities, labels, groups, **kwargs)
        if expected != actual:
            raise AssertionError({'reference': expected, 'optimized': actual})
        timings = {'reference': [], 'optimized': []}
        for name, function in (('reference', reference), ('optimized', fit_validation_threshold)):
            for _ in range(3):
                start = time.perf_counter()
                report = function(probabilities, labels, groups, **kwargs)
                timings[name].append(time.perf_counter() - start)
                if report != expected:
                    raise AssertionError('Calibration result changed between timing runs')
        results.append({'groups': group_count, 'rows': group_count,
            'median_seconds': {key: statistics.median(value) for key, value in timings.items()},
            'samples_seconds': timings, 'full_output_identical': True,
            'output_sha256': hashlib.sha256(json.dumps(expected, sort_keys=True).encode()).hexdigest()})
    source = Path(__file__).resolve().parents[1] / 'metrics.py'
    return {'scope': 'validation-threshold metadata only; not model training or live FPS',
        'synthetic_only': True, 'reference_source_sha256': hashlib.sha256(
            Path(__file__).with_name('reference_metrics_before.py').read_bytes()).hexdigest(),
        'optimized_source_sha256': hashlib.sha256(source.read_bytes()).hexdigest(), 'results': results}


if __name__ == '__main__':
    print(json.dumps(run(), sort_keys=True, indent=2))
