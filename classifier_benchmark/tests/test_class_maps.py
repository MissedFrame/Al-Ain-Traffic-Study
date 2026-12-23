"""A class map keeps a label's ambiguity, and the UVH-26 map agrees with production wherever it should."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import tempfile
import unittest

from classifier_benchmark import class_maps
from dataset_tools.capture_classes import load_capture_taxonomy
from study_classification.uvh26_matching import matching_policy

UVH26_LABELS = ('Hatchback', 'Sedan', 'SUV', 'MUV', 'Bus', 'Truck', 'Three-wheeler', 'Two-wheeler', 'LCV', 'Mini-bus',
                'Tempo-traveller', 'Bicycle', 'Van', 'Others')
FOUR_CLASS_SCHEME = 'alain-lvmvhv-mc-v1-draft'
# Production sends every `lcv` to MV. The capture map keeps it open between a pickup (LV), a van (MV) and a
# small rigid truck (HV), so it settles on no four-class code until other views or a human say which.
KNOWN_DIFFERENCES_FROM_PRODUCTION = {'lcv': ('MV', None)}
LABELS_PRODUCTION_LEAVES_UNMAPPED = {'muv', 'threewheeler', 'bicycle', 'others'}


def example_document():
    return {'schema_version': 1, 'detector': 'fixture', 'capture_taxonomy': 'vehicle-capture-classes-v1-draft',
            'labels': {'sedan': ['CAR'], 'truck': ['RIGID_TRUCK_2_AXLE', 'ARTICULATED_TRUCK'], 'person': []}}


class Uvh26ClassMapTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.taxonomy = load_capture_taxonomy()
        cls.class_map = class_maps.load_class_map(class_maps.CLASS_MAP_DIRECTORY / 'uvh26.json', cls.taxonomy)

    def four_class(self, label):
        return class_maps.resolve_candidates(self.taxonomy, level=FOUR_CLASS_SCHEME, candidates=self.class_map.candidates(label))

    def test_covers_exactly_the_fourteen_detector_labels(self):
        self.class_map.require_label_space(UVH26_LABELS)
        self.assertEqual(len(self.class_map.candidates_by_label_key), len(UVH26_LABELS))

    def test_matches_the_label_list_shipped_with_the_checkpoint_when_it_is_installed(self):
        shipped = class_maps.PROJECT_ROOT / '.toolchain/uvh26/uvh_classes.txt'
        if not shipped.is_file():
            self.skipTest('UVH-26 assets are not installed')
        self.assertEqual(tuple(shipped.read_text(encoding='utf-8').split()), UVH26_LABELS)

    def test_reads_a_label_in_the_detector_spelling_or_the_production_key(self):
        self.assertEqual(self.class_map.candidates('Two-wheeler'), ('MOTORCYCLE',))
        self.assertEqual(self.class_map.candidates('twowheeler'), ('MOTORCYCLE',))

    def test_keeps_a_label_that_spans_capture_classes_open(self):
        self.assertEqual(set(self.class_map.candidates('Truck')), {'RIGID_TRUCK_2_AXLE', 'RIGID_TRUCK_3_PLUS_AXLE',
                                                                   'RIGID_TRUCK_AXLES_NOT_VISIBLE', 'ARTICULATED_TRUCK'})
        self.assertEqual(self.class_map.candidates('Bicycle'), ())

    def test_agrees_with_production_on_the_four_classes_except_for_the_listed_differences(self):
        production = matching_policy()['class_map']
        differences = {label: (study_class, self.four_class(label)) for label, study_class in production.items()
                       if self.four_class(label) != study_class}
        self.assertEqual(differences, KNOWN_DIFFERENCES_FROM_PRODUCTION)

    def test_names_the_labels_production_leaves_unmapped(self):
        unmapped = set(self.class_map.candidates_by_label_key) - set(matching_policy()['class_map'])
        self.assertEqual(unmapped, LABELS_PRODUCTION_LEAVES_UNMAPPED)
        self.assertEqual({label: self.four_class(label) for label in sorted(unmapped)},
                         {'bicycle': None, 'muv': None, 'others': None, 'threewheeler': None})


class ResolveCandidatesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.taxonomy = load_capture_taxonomy()

    def resolve(self, level, candidates):
        return class_maps.resolve_candidates(self.taxonomy, level=level, candidates=candidates)

    def test_a_candidate_set_can_settle_one_scheme_and_not_another(self):
        trucks = ['RIGID_TRUCK_2_AXLE', 'RIGID_TRUCK_3_PLUS_AXLE']
        self.assertEqual(self.resolve(FOUR_CLASS_SCHEME, trucks), 'HV')
        self.assertIsNone(self.resolve('itc-7-class-v1-draft', trucks))
        self.assertIsNone(self.resolve(class_maps.CAPTURE_LEVEL, trucks))
        self.assertEqual(self.resolve('itc-7-class-v1-draft', ['MINIBUS', 'BUS']), '4')

    def test_a_single_candidate_settles_the_capture_level(self):
        self.assertEqual(self.resolve(class_maps.CAPTURE_LEVEL, ['PICKUP']), 'PICKUP')

    def test_an_open_client_definition_never_resolves(self):
        self.assertIsNone(self.resolve('itc-7-class-v1-draft', ['PICKUP']))
        self.assertIsNone(self.resolve(FOUR_CLASS_SCHEME, ['OTHER']))
        self.assertIsNone(self.resolve(FOUR_CLASS_SCHEME, ['OTHER', 'BUS']))

    def test_no_candidates_resolve_to_nothing(self):
        for level in (class_maps.CAPTURE_LEVEL, FOUR_CLASS_SCHEME):
            self.assertIsNone(self.resolve(level, []))

    def test_lists_the_codes_of_a_level_and_rejects_an_unknown_one(self):
        self.assertEqual(list(class_maps.level_codes(self.taxonomy, FOUR_CLASS_SCHEME)), ['LV', 'MV', 'HV', 'MC'])
        self.assertEqual(len(class_maps.level_codes(self.taxonomy, class_maps.CAPTURE_LEVEL)), 11)
        with self.assertRaisesRegex(ValueError, 'Unknown scoring level'):
            class_maps.level_codes(self.taxonomy, 'no-such-scheme')


class ClassMapValidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.taxonomy = load_capture_taxonomy()

    def setUp(self):
        self.document = example_document()

    def rejected(self, pattern):
        return self.assertRaisesRegex(ValueError, pattern)

    def test_loads_from_a_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'fixture.json'
            path.write_text(json.dumps(self.document), encoding='utf-8')
            class_map = class_maps.class_map_from_argument(str(path), self.taxonomy)
        self.assertEqual(class_map.detector, 'fixture')
        self.assertEqual(class_map.candidates('truck'), ('RIGID_TRUCK_2_AXLE', 'ARTICULATED_TRUCK'))
        self.assertEqual(class_map.candidates('person'), ())

    def test_rejects_a_missing_or_extra_key(self):
        extra = {**self.document, 'notes': 'free text'}
        del self.document['detector']
        for document in (self.document, extra):
            with self.rejected('exactly the keys'):
                class_maps.validate_class_map(document, self.taxonomy)

    def test_rejects_another_schema_or_taxonomy(self):
        other_taxonomy = {**self.document, 'capture_taxonomy': 'some-other-taxonomy'}
        self.document['schema_version'] = 2
        with self.rejected('schema_version'):
            class_maps.validate_class_map(self.document, self.taxonomy)
        with self.rejected('targets'):
            class_maps.validate_class_map(other_taxonomy, self.taxonomy)

    def test_rejects_an_unknown_capture_class(self):
        self.document['labels']['sedan'] = ['LV']
        with self.rejected('unknown capture class LV'):
            class_maps.validate_class_map(self.document, self.taxonomy)

    def test_rejects_candidates_that_are_not_a_list_or_repeat(self):
        not_a_list = copy.deepcopy(self.document)
        not_a_list['labels']['sedan'] = 'CAR'
        with self.rejected('must be a list'):
            class_maps.validate_class_map(not_a_list, self.taxonomy)
        self.document['labels']['sedan'] = ['CAR', 'CAR']
        with self.rejected('listed twice'):
            class_maps.validate_class_map(self.document, self.taxonomy)

    def test_rejects_two_spellings_of_one_label(self):
        self.document['labels']['Se-dan'] = ['CAR']
        with self.rejected('repeats an earlier label'):
            class_maps.validate_class_map(self.document, self.taxonomy)

    def test_rejects_an_empty_label_list(self):
        self.document['labels'] = {}
        with self.rejected('non-empty object'):
            class_maps.validate_class_map(self.document, self.taxonomy)

    def test_names_every_label_of_a_run_that_the_map_omits(self):
        class_map = class_maps.validate_class_map(self.document, self.taxonomy)
        class_map.require_label_space(['Sedan', 'truck'])
        with self.rejected('does not cover: bus, van'):
            class_map.require_label_space(['sedan', 'van', 'bus'])
        with self.rejected('no entry for label'):
            class_map.candidates('van')


class IdentityClassMapTests(unittest.TestCase):
    def test_maps_every_capture_class_code_to_itself(self):
        taxonomy = load_capture_taxonomy()
        identity = class_maps.class_map_from_argument('identity', taxonomy)
        codes = class_maps.capture_codes(taxonomy)
        identity.require_label_space(codes)
        self.assertEqual([identity.candidates(code) for code in codes], [(code,) for code in codes])
        with self.assertRaisesRegex(ValueError, 'does not cover: sedan'):
            identity.require_label_space([*codes, 'sedan'])


if __name__ == '__main__':
    unittest.main()
