"""Protocol and single-process controls without starting cameras or training."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from training_tools.gates import single_training_process, validate_protocol


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='cpu-protocol-test-only-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / 'protocol.json'
        self.metadata = {'dataset_version': 'synthetic-study', 'taxonomy_version': 'synthetic-taxonomy'}
        self.protocol = {'schema_version': 1, 'protocol_id': 'synthetic-exploratory',
            **self.metadata, 'status': 'draft', 'unit': 'physical_vehicle_group',
            'selection_split': 'validation', 'test_policy': 'sealed_not_decoded',
            'approved_by': None, 'approved_at': None,
            'acceptance': {'per_class_recall': None, 'min_coverage': None}}

    def check(self, protocol):
        self.path.write_text(json.dumps(protocol))
        return validate_protocol(self.path, self.metadata)

    def test_missing_or_draft_protocol_never_approves_release(self):
        result = validate_protocol(None, self.metadata)
        self.assertEqual(result['status'], 'draft')
        self.assertFalse(result['release_approved'])
        result = self.check(self.protocol)
        self.assertFalse(result['release_approved'])
        self.assertEqual(result['selection_split'], 'validation')

    def test_approved_metadata_still_does_not_approve_a_model(self):
        protocol = copy.deepcopy(self.protocol)
        protocol.update(status='approved', approved_by='SYNTHETIC TEST ASSERTION ONLY',
                        approved_at='2026-11-07T12:00:00Z')
        protocol['acceptance'] = {'per_class_recall': dict.fromkeys(('LV', 'MV', 'HV', 'MC'), .1),
                                  'min_coverage': .1}
        self.assertFalse(self.check(protocol)['release_approved'])

    def test_protocol_cannot_tune_on_test_or_change_the_independent_unit(self):
        changes = ({'selection_split': 'test'}, {'test_policy': 'available'},
                   {'unit': 'frame'}, {'dataset_version': 'different'},
                   {'taxonomy_version': 'different'}, {'schema_version': True})
        for change in changes:
            with self.subTest(change=change), self.assertRaises((ValueError, TypeError)):
                self.check({**self.protocol, **change})

    def test_approval_requires_explicit_finite_targets_and_actual_timestamp(self):
        for changes in ({'status': 'approved'}, {'approved_by': 'fake'},
                        {'approved_at': '2099-01-01T00:00:00Z'}):
            with self.subTest(changes=changes), self.assertRaises((ValueError, TypeError)):
                self.check({**self.protocol, **changes})
        for bad in (float('nan'), float('inf'), True, -1, 2):
            protocol = copy.deepcopy(self.protocol)
            protocol['acceptance']['min_coverage'] = bad
            with self.subTest(value=bad), self.assertRaises((ValueError, TypeError)):
                self.check(protocol)


class ProcessGuardTests(unittest.TestCase):
    def test_only_one_process_marker_can_be_owned_and_released(self):
        with tempfile.TemporaryDirectory(prefix='cpu-slot-test-only-') as directory:
            with patch('training_tools.gates.PROJECT_ROOT', Path(directory)):
                marker = Path(directory) / '.toolchain/cpu-training-process.json'
                with single_training_process():
                    self.assertTrue(marker.is_file())
                    original = marker.read_bytes()
                    with self.assertRaises(FileExistsError), single_training_process():
                        self.fail('Second training process entered the exclusive slot')
                    self.assertEqual(marker.read_bytes(), original)
                self.assertFalse(marker.exists())

    def test_preexisting_stale_marker_is_preserved_for_operator_inspection(self):
        with tempfile.TemporaryDirectory(prefix='cpu-slot-test-only-') as directory:
            marker = Path(directory) / '.toolchain/cpu-training-process.json'
            marker.parent.mkdir()
            marker.write_text('SYNTHETIC PREEXISTING MARKER')
            with patch('training_tools.gates.PROJECT_ROOT', Path(directory)):
                with self.assertRaises(FileExistsError), single_training_process():
                    self.fail('Stale marker was silently removed')
                self.assertEqual(marker.read_text(), 'SYNTHETIC PREEXISTING MARKER')


if __name__ == '__main__':
    unittest.main()
