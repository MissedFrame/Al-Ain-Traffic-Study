"""Capture-class mappings must never drop a class or invent a client definition."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import tempfile
import unittest

from dataset_tools.capture_classes import (
    DEFAULT_CAPTURE_TAXONOMY, NO_CAPTURE_CLASS, load_capture_taxonomy, reporting_code, scheme_counts,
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

    def test_rejects_a_capture_code_reserved_for_tracks_without_a_capture_class(self):
        self.taxonomy['classes'][0]['code'] = NO_CAPTURE_CLASS
        with self.rejected('reserved'):
            load_capture_taxonomy(self.path)


class SchemeCountTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.taxonomy = load_capture_taxonomy()

    def setUp(self):
        self.capture_counts = {'MOTORCYCLE': 3, 'CAR': 40, 'PICKUP': 7, 'VAN': 5, 'MINIBUS': 2, 'BUS': 1,
                               'RIGID_TRUCK_2_AXLE': 4, 'RIGID_TRUCK_3_PLUS_AXLE': 6,
                               'RIGID_TRUCK_AXLES_NOT_VISIBLE': 8, 'ARTICULATED_TRUCK': 9, 'OTHER': 10,
                               'THREE_WHEELER': 4, NO_CAPTURE_CLASS: 11}

    def columns_total(self, counts):
        return (sum(counts['codes'].values()) + sum(entry['count'] for entry in counts['awaiting_definition'])
                + counts['no_capture_class'])

    def test_every_scheme_keeps_the_total_and_drops_no_track(self):
        for scheme in self.taxonomy['reporting_schemes']:
            with self.subTest(scheme=scheme):
                counts = scheme_counts(self.taxonomy, scheme=scheme, capture_counts=self.capture_counts)
                self.assertEqual(counts['total'], 110)
                self.assertEqual(self.columns_total(counts), 110)
                self.assertEqual(counts['no_capture_class'], 11)
                self.assertEqual(list(counts['codes']), list(self.taxonomy['reporting_schemes'][scheme]['codes']))

    def test_seven_class_list_groups_buses_and_leaves_open_classes_out_of_every_code(self):
        counts = scheme_counts(self.taxonomy, scheme=ITC_SEVEN_CLASS, capture_counts=self.capture_counts)
        self.assertEqual(counts['codes'], {'1': 3, '2': 40, '3': 5, '4': 3, '5': 4, '6': 6, '7': 9})
        self.assertEqual([(entry['capture_class'], entry['count'], entry['question_id'])
                          for entry in counts['awaiting_definition']],
                         [('PICKUP', 7, 'pickup_class'), ('RIGID_TRUCK_AXLES_NOT_VISIBLE', 8, 'axles_not_visible'),
                          ('OTHER', 10, 'other_vehicles'), ('THREE_WHEELER', 4, 'three_wheeler_class')])

    def test_three_wheeler_awaits_its_open_question_in_every_scheme_and_joins_no_other_class(self):
        without_three_wheelers = {code: count for code, count in self.capture_counts.items() if code != 'THREE_WHEELER'}
        for scheme in self.taxonomy['reporting_schemes']:
            with self.subTest(scheme=scheme):
                self.assertIsNone(reporting_code(self.taxonomy, scheme=scheme, capture_class='THREE_WHEELER'))
                counts = scheme_counts(self.taxonomy, scheme=scheme, capture_counts=self.capture_counts)
                self.assertEqual(counts['codes'],
                                 scheme_counts(self.taxonomy, scheme=scheme, capture_counts=without_three_wheelers)['codes'])
                self.assertEqual([(entry['count'], entry['question_id']) for entry in counts['awaiting_definition']
                                  if entry['capture_class'] == 'THREE_WHEELER'], [(4, 'three_wheeler_class')])

    def test_pickup_awaits_its_open_question_in_both_client_lists(self):
        question = next(item['question'] for item in self.taxonomy['open_questions'] if item['id'] == 'pickup_class')
        for scheme in (ITC_SEVEN_CLASS, ITC_SIX_GROUP):
            with self.subTest(scheme=scheme):
                counts = scheme_counts(self.taxonomy, scheme=scheme, capture_counts=self.capture_counts)
                self.assertEqual(counts['awaiting_definition'][0],
                                 {'capture_class': 'PICKUP', 'name': 'Pickup', 'count': 7,
                                  'question_id': 'pickup_class', 'question': question})

    def test_awaiting_columns_stay_present_at_zero_and_missing_classes_count_as_zero(self):
        counts = scheme_counts(self.taxonomy, scheme=ITC_SIX_GROUP, capture_counts={'CAR': 2})
        self.assertEqual(counts['codes'], {'MOTORCYCLES': 0, 'PASSENGER_CARS': 2, 'BUSES': 0, 'HGV': 0, 'LGV': 0,
                                           'OTHER': 0})
        self.assertEqual([(entry['capture_class'], entry['count'], entry['question_id'])
                          for entry in counts['awaiting_definition']],
                         [('PICKUP', 0, 'pickup_class'), ('RIGID_TRUCK_2_AXLE', 0, 'two_axle_rigid_group'),
                          ('RIGID_TRUCK_AXLES_NOT_VISIBLE', 0, 'two_axle_rigid_group'),
                          ('THREE_WHEELER', 0, 'three_wheeler_class')])
        self.assertEqual((counts['no_capture_class'], counts['total']), (0, 2))

    def test_four_class_scheme_reproduces_the_study_class_counts_of_mapped_classes(self):
        counts = scheme_counts(self.taxonomy, scheme=LEGACY_FOUR_CLASS, capture_counts=self.capture_counts)
        self.assertEqual(counts['codes'], {'LV': 47, 'MV': 7, 'HV': 28, 'MC': 3})
        self.assertEqual([(entry['capture_class'], entry['count']) for entry in counts['awaiting_definition']],
                         [('OTHER', 10), ('THREE_WHEELER', 4)])

    def test_rejects_unknown_keys_schemes_and_counts_that_are_not_whole_numbers(self):
        for scheme, capture_counts, pattern in (
                (ITC_SEVEN_CLASS, {**self.capture_counts, 'SEDAN': 1}, 'Unknown capture class'),
                (ITC_SEVEN_CLASS, {**self.capture_counts, 'LV': 1}, 'Unknown capture class'),
                ('itc-9-class', self.capture_counts, 'Unknown reporting scheme'),
                (ITC_SEVEN_CLASS, {**self.capture_counts, 'CAR': -1}, 'whole number'),
                (ITC_SEVEN_CLASS, {**self.capture_counts, 'CAR': 1.0}, 'whole number'),
                (ITC_SEVEN_CLASS, {**self.capture_counts, 'CAR': True}, 'whole number')):
            with self.subTest(scheme=scheme, pattern=pattern), self.assertRaisesRegex(ValueError, pattern):
                scheme_counts(self.taxonomy, scheme=scheme, capture_counts=capture_counts)


if __name__ == '__main__':
    unittest.main()
