"""Bounded adversarial configuration probe, independent of any real dataset."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile

from training_tools.data import Preprocessing
from training_tools.engine import TrainingSettings
from training_tools.gates import prepare_training, validate_protocol


def run():
    cases = 0
    rejected = 0
    unexpected = []
    def expect_rejection(label, function):
        nonlocal cases, rejected
        cases += 1
        try:
            result = function()
            if isinstance(result, dict) and result.get('valid') is False:
                rejected += 1
            else:
                unexpected.append({'case': label, 'outcome': 'accepted'})
        except (ValueError, TypeError):
            rejected += 1  # documented constructor/validator rejection boundary
        except Exception as exc:
            unexpected.append({'case': label, 'exception': type(exc).__name__, 'message': str(exc)})
    wrong = (None, True, [], {}, 'invalid', -1, float('nan'), float('inf'))
    for field in ('epochs', 'batch_size', 'threads', 'seed', 'patience', 'input_size',
                  'max_groups', 'max_steps', 'learning_rate', 'confidence_threshold'):
        for index, value in enumerate(wrong):
            expect_rejection(f'settings.{field}.{index}',
                lambda field=field, value=value: TrainingSettings(**{field: value}).validate())
    for index, value in enumerate((None, [], {}, 'invalid', -1)):
        expect_rejection(f'settings.channels_last.{index}',
            lambda value=value: TrainingSettings(channels_last=value).validate())
    for field in ('input_size', 'margin', 'pad_value', 'frame_cache_bytes'):
        for index, value in enumerate(wrong):
            expect_rejection(f'preprocessing.{field}.{index}',
                lambda field=field, value=value: Preprocessing(**{field: value}))
    for index, candidate in enumerate((None, True, [], {}, 'unapproved', 8)):
        expect_rejection(f'gate.candidate.{index}',
            lambda candidate=candidate: prepare_training(Path('missing-test-root'), candidate=candidate))
    with tempfile.TemporaryDirectory(prefix='protocol-probe-test-only-') as directory:
        path = Path(directory) / 'protocol.json'
        metadata = {'dataset_version': 'synthetic', 'taxonomy_version': 'synthetic'}
        base = {'schema_version': 1, 'protocol_id': 'synthetic-exploratory', **metadata,
            'status': 'draft', 'unit': 'physical_vehicle_group', 'selection_split': 'validation',
            'test_policy': 'sealed_not_decoded', 'approved_by': None, 'approved_at': None,
            'acceptance': {'per_class_recall': None, 'min_coverage': None}}
        for field in ('schema_version', 'protocol_id', 'dataset_version', 'taxonomy_version',
                      'status', 'unit', 'selection_split', 'test_policy', 'acceptance'):
            for index, value in enumerate((None, True, [], {}, 8, 'invalid')):
                def check(field=field, value=value):
                    if field == 'protocol_id' and value == 'invalid':
                        value = 'invalid protocol id with spaces'
                    path.write_text(json.dumps({**base, field: value}))
                    return validate_protocol(path, metadata)
                expect_rejection(f'protocol.{field}.{index}', check)
    return {'scope': 'synthetic input constructors and explicit rejection boundaries',
        'cases': cases, 'rejected': rejected, 'unexpected': unexpected,
        'unexpected_exceptions': sum('exception' in case for case in unexpected),
        'synthetic_only': True}


if __name__ == '__main__':
    print(json.dumps(run(), sort_keys=True, indent=2))
