"""Capture-class mappings must never drop a class or invent a client definition."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import tempfile
import unittest

from dataset_tools.capture_classes import (
    DEFAULT_CAPTURE_TAXONOMY, load_capture_taxonomy, reporting_code,
)

ITC_SEVEN_CLASS = 'itc-7-class-v1-draft'
ITC_SIX_GROUP = 'itc-6-group-v1-draft'
LEGACY_FOUR_CLASS = 'alain-lvmvhv-mc-v1-draft'


class PublishedCaptureTaxonomyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.taxonomy = load_capture_taxonomy()

    def test_every_scheme_accounts_for_every_capture_class(self):
        capture_codes = {item['code'] for item in self.taxonomy['classes']}
        self.assertEqual(set(self.taxonomy['reporting_schemes']), {ITC_SEVEN_CLASS, ITC_SIX_GROUP, LEGACY_FOUR_CLASS})
        for scheme in self.taxonomy['reporting_schemes'].values():
            self.assertEqual(set(scheme['mapping']), capture_codes)

    def test_buses_stay_separate_from_goods_vehicles_in_both_client_lists(self):
        for capture_class in ('MINIBUS', 'BUS'):
            self.assertEqual(reporting_code(self.taxonomy, scheme=ITC_SEVEN_CLASS, capture_class=capture_class), '4')
            self.assertEqual(reporting_code(self.taxonomy, scheme=ITC_SIX_GROUP, capture_class=capture_class), 'BUSES')

    def test_pickup_waits_for_the_client_definition_but_keeps_its_legacy_class(self):
        self.assertIsNone(reporting_code(self.taxonomy, scheme=ITC_SEVEN_CLASS, capture_class='PICKUP'))
        self.assertIsNone(reporting_code(self.taxonomy, scheme=ITC_SIX_GROUP, capture_class='PICKUP'))
        self.assertEqual(reporting_code(self.taxonomy, scheme=LEGACY_FOUR_CLASS, capture_class='PICKUP'), 'LV')

    def test_legacy_grouping_matches_the_existing_four_class_taxonomy(self):
        legacy = json.loads((DEFAULT_CAPTURE_TAXONOMY.parent / f'{LEGACY_FOUR_CLASS}.json').read_text(encoding='utf-8'))
        mapping = self.taxonomy['reporting_schemes'][LEGACY_FOUR_CLASS]['mapping']
        self.assertEqual({target for target in mapping.values() if target is not None},
                         {item['code'] for item in legacy['classes']})
        self.assertEqual((mapping['MINIBUS'], mapping['BUS'], mapping['VAN'], mapping['ARTICULATED_TRUCK']),
                         ('MV', 'HV', 'MV', 'HV'))

    def test_client_lists_stay_marked_unverified(self):
        for scheme_id in (ITC_SEVEN_CLASS, ITC_SIX_GROUP):
            self.assertEqual(self.taxonomy['reporting_schemes'][scheme_id]['status'], 'unverified')


class CaptureTaxonomyValidationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'taxonomy.json'
        self.taxonomy = copy.deepcopy(load_capture_taxonomy())
        self.scheme = self.taxonomy['reporting_schemes'][ITC_SEVEN_CLASS]

    def rejected(self, pattern):
        self.path.write_text(json.dumps(self.taxonomy), encoding='utf-8')
        return self.assertRaisesRegex(ValueError, pattern)

    def test_rejects_a_scheme_that_omits_a_capture_class(self):
        del self.scheme['mapping']['VAN']
        with self.rejected('every capture class'):
            load_capture_taxonomy(self.path)

    def test_rejects_a_target_outside_the_scheme(self):
        self.scheme['mapping']['VAN'] = '9'
        with self.rejected('outside the scheme'):
            load_capture_taxonomy(self.path)

    def test_rejects_an_unmapped_class_without_an_open_question(self):
        del self.scheme['pending']['PICKUP']
        with self.rejected('open question'):
            load_capture_taxonomy(self.path)

    def test_rejects_a_pending_entry_for_an_unknown_question(self):
        self.scheme['pending']['PICKUP'] = 'never_asked'
        with self.rejected('open question'):
            load_capture_taxonomy(self.path)

    def test_rejects_duplicate_capture_codes(self):
        self.taxonomy['classes'].append(copy.deepcopy(self.taxonomy['classes'][0]))
        with self.rejected('Duplicate capture class'):
            load_capture_taxonomy(self.path)


if __name__ == '__main__':
    unittest.main()
