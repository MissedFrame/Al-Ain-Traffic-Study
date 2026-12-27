"""Client class lists are derived from capture classes without guessing an open definition."""

import hashlib
import unittest

from dataset_tools.capture_classes import DEFAULT_CAPTURE_TAXONOMY, NO_CAPTURE_CLASS, load_capture_taxonomy
from traffic_api.reporting_schemes import CLIENT_SCHEMES, NO_CAPTURE_CLASS_LABEL, reporting_schemes


class ReportingSchemeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.taxonomy = load_capture_taxonomy()

    def setUp(self):
        capture_classes = [item['code'] for item in self.taxonomy['classes']]
        capture_counts = {**dict.fromkeys(capture_classes, 0), 'CAR': 5, 'PICKUP': 2, 'MINIBUS': 1, 'BUS': 1,
                          'RIGID_TRUCK_2_AXLE': 3, 'OTHER': 1, NO_CAPTURE_CLASS: 4}
        self.classification = {'state': 'exploratory', 'model_id': 'google/siglip2-base-patch16-256',
                               'policy_id': 'zero_shot_track_v2', 'observed_facts_sha256': 'd' * 64,
                               'counts': {'LV': 8, 'MV': 1, 'HV': 4, 'MC': 0, 'UNKNOWN': 4},
                               'capture_counts': capture_counts}

    def columns(self, scheme, kind):
        return [column for column in scheme['columns'] if column['kind'] == kind]

    def test_summaries_without_capture_classes_have_no_client_lists(self):
        four_class_only = {key: value for key, value in self.classification.items() if key != 'capture_counts'}
        self.assertIsNone(reporting_schemes(four_class_only))
        self.assertIsNone(reporting_schemes({'state': 'unavailable'}))

    def test_block_names_the_mapping_and_shows_both_unverified_client_lists(self):
        block = reporting_schemes(self.classification)
        self.assertEqual(set(block), {'taxonomy_version', 'taxonomy_sha256', 'total', 'schemes'})
        self.assertEqual(block['taxonomy_version'], self.taxonomy['version'])
        self.assertEqual(block['taxonomy_sha256'], hashlib.sha256(DEFAULT_CAPTURE_TAXONOMY.read_bytes()).hexdigest())
        self.assertEqual(block['total'], 17)
        self.assertEqual(CLIENT_SCHEMES, ('itc-7-class-v1-draft', 'itc-6-group-v1-draft'))
        self.assertEqual([scheme['scheme'] for scheme in block['schemes']], list(CLIENT_SCHEMES))
        for scheme in block['schemes']:
            definition = self.taxonomy['reporting_schemes'][scheme['scheme']]
            self.assertEqual((scheme['name'], scheme['status']), (definition['name'], 'unverified'))

    def test_columns_follow_the_list_then_open_classes_then_tracks_without_a_capture_class(self):
        for scheme in reporting_schemes(self.classification)['schemes']:
            with self.subTest(scheme=scheme['scheme']):
                definition = self.taxonomy['reporting_schemes'][scheme['scheme']]
                awaiting = [code for code, target in definition['mapping'].items() if target is None]
                self.assertEqual([(column['kind'], column['code']) for column in scheme['columns']],
                                 [*(('code', code) for code in definition['codes']),
                                  *(('awaiting_definition', code) for code in awaiting),
                                  ('no_capture_class', None)])
                self.assertEqual([column['label'] for column in self.columns(scheme, 'code')],
                                 list(definition['codes'].values()))
                self.assertEqual(scheme['columns'][-1], {'kind': 'no_capture_class', 'code': None,
                                                         'label': NO_CAPTURE_CLASS_LABEL, 'count': 4})
                self.assertEqual(sum(column['count'] for column in scheme['columns']), 17)

    def test_nothing_is_guessed_for_a_class_the_client_has_not_defined(self):
        seven_class, six_group = reporting_schemes(self.classification)['schemes']
        question = next(item['question'] for item in self.taxonomy['open_questions'] if item['id'] == 'pickup_class')
        for scheme in (seven_class, six_group):
            self.assertEqual(self.columns(scheme, 'awaiting_definition')[0],
                             {'kind': 'awaiting_definition', 'code': 'PICKUP', 'label': 'Pickup', 'count': 2,
                              'question_id': 'pickup_class', 'question': question})
        self.assertEqual({column['code']: column['count'] for column in self.columns(seven_class, 'code')},
                         {'1': 0, '2': 5, '3': 0, '4': 2, '5': 3, '6': 0, '7': 0})
        self.assertEqual({column['code']: column['count'] for column in self.columns(six_group, 'code')},
                         {'MOTORCYCLES': 0, 'PASSENGER_CARS': 5, 'BUSES': 2, 'HGV': 0, 'LGV': 0, 'OTHER': 1})
        self.assertEqual({column['code']: (column['count'], column['question_id'])
                          for column in self.columns(six_group, 'awaiting_definition')},
                         {'PICKUP': (2, 'pickup_class'), 'RIGID_TRUCK_2_AXLE': (3, 'two_axle_rigid_group'),
                          'RIGID_TRUCK_AXLES_NOT_VISIBLE': (0, 'two_axle_rigid_group'),
                          'THREE_WHEELER': (0, 'three_wheeler_class')})

    def test_three_wheelers_await_a_definition_in_both_lists_and_are_not_other_vehicles(self):
        counts = {**self.classification['counts'], 'UNKNOWN': 6}
        capture_counts = {**self.classification['capture_counts'], 'THREE_WHEELER': 2}
        block = reporting_schemes({**self.classification, 'counts': counts, 'capture_counts': capture_counts})
        question = next(item['question'] for item in self.taxonomy['open_questions'] if item['id'] == 'three_wheeler_class')
        for scheme in block['schemes']:
            with self.subTest(scheme=scheme['scheme']):
                self.assertEqual([column for column in self.columns(scheme, 'awaiting_definition') if column['code'] == 'THREE_WHEELER'],
                                 [{'kind': 'awaiting_definition', 'code': 'THREE_WHEELER', 'label': 'Three-wheeler', 'count': 2,
                                   'question_id': 'three_wheeler_class', 'question': question}])
                self.assertEqual(sum(column['count'] for column in scheme['columns']), 19)
        other_vehicles = next(column for column in self.columns(block['schemes'][1], 'code') if column['code'] == 'OTHER')
        self.assertEqual(other_vehicles['count'], 1)

    def test_rejects_capture_counts_that_do_not_cover_the_classified_motor_tracks(self):
        capture_counts = self.classification['capture_counts']
        for changed in ({**capture_counts, 'CAR': 6}, {**capture_counts, NO_CAPTURE_CLASS: 0},
                        {**capture_counts, 'LV': 0}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                reporting_schemes({**self.classification, 'capture_counts': changed})


if __name__ == '__main__':
    unittest.main()
