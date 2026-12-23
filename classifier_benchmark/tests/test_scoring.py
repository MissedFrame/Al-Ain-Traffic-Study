"""Scores are checked against a fifteen-track fixture small enough to count by hand."""
from __future__ import annotations

import csv
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import tempfile
from typing import NamedTuple
import unittest

from classifier_benchmark import contract, scoring
from classifier_benchmark.class_maps import CAPTURE_LEVEL, CLASS_MAP_DIRECTORY, identity_class_map, load_class_map, validate_class_map
from classifier_benchmark.voting import ABSTAINED, CLASSES, NOT_A_VEHICLE
from dataset_tools.capture_classes import load_capture_taxonomy

FOUR_CLASS = 'alain-lvmvhv-mc-v1-draft'
SEVEN_CLASS = 'itc-7-class-v1-draft'

TAXONOMY = {
    'version': 'fixture-taxonomy',
    'classes': [{'code': code, 'name': name} for code, name in (
        ('CAR', 'Car'), ('PICKUP', 'Pickup'), ('VAN', 'Van'), ('TRUCK_2', 'Two-axle truck'), ('TRUCK_3', 'Three-axle truck'),
        ('OTHER', 'Other'))],
    'reporting_schemes': {
        FOUR_CLASS: {
            'codes': {'LV': 'Light vehicle', 'MV': 'Medium vehicle', 'HV': 'Heavy vehicle', 'MC': 'Motorcycle'},
            'mapping': {'CAR': 'LV', 'PICKUP': 'LV', 'VAN': 'MV', 'TRUCK_2': 'HV', 'TRUCK_3': 'HV', 'OTHER': None},
            'pending': {'OTHER': 'other_vehicles'}},
        SEVEN_CLASS: {
            'codes': {'2': 'Cars', '3': 'Vans', '5': 'Two-axle rigid', '6': 'Three-axle rigid'},
            'mapping': {'CAR': '2', 'PICKUP': None, 'VAN': '3', 'TRUCK_2': '5', 'TRUCK_3': '6', 'OTHER': None},
            'pending': {'PICKUP': 'pickup_class', 'OTHER': 'other_vehicles'}},
    },
    'open_questions': [{'id': 'pickup_class', 'question': 'Is a pickup a car?'},
                       {'id': 'other_vehicles', 'question': 'How are other vehicles reported?'}],
    'ambiguity_reasons': ['occlusion', 'blur'],
}

DETECTOR_MAP = {'schema_version': 1, 'detector': 'fixture-detector', 'capture_taxonomy': 'fixture-taxonomy',
                'labels': {'car': ['CAR'], 'van': ['VAN'], 'truck': ['TRUCK_2', 'TRUCK_3'], 'light': ['PICKUP', 'VAN'],
                           'other': ['OTHER'], 'bicycle': []}}

class FixtureTrack(NamedTuple):
    human: str | None
    ambiguity_reason: str
    detector_labels: list[str]
    classifier_labels: list[str]


TRACKS = {
    't01': FixtureTrack('CAR', '', ['car'], ['CAR']),
    't02': FixtureTrack('CAR', '', ['car', 'car', 'van'], ['VAN']),
    't03': FixtureTrack('CAR', '', ['van'], ['CAR']),
    't04': FixtureTrack('PICKUP', '', ['light'], ['PICKUP']),
    't05': FixtureTrack('VAN', '', ['van'], ['VAN']),
    't06': FixtureTrack('VAN', '', ['car', 'van'], ['VAN']),
    't07': FixtureTrack('TRUCK_2', '', ['truck'], ['TRUCK_2']),
    't08': FixtureTrack('TRUCK_3', '', ['truck', 'truck'], ['TRUCK_2']),
    't09': FixtureTrack('OTHER', '', ['other'], ['OTHER']),
    't10': FixtureTrack('not_applicable', '', ['bicycle'], ['CAR']),
    't11': FixtureTrack('not_applicable', '', ['car'], ['CAR']),
    't12': FixtureTrack('unresolved', 'occlusion', ['car'], ['CAR']),
    't13': FixtureTrack(None, '', [], []),
    't14': FixtureTrack('CAR', '', [], ['CAR']),
    't15': FixtureTrack('VAN', '', ['bicycle'], ['VAN']),
}


def manifest():
    return {
        'schema_version': 1, 'dataset_id': 'fixture-clip',
        'source': {'file': 'fixture.mp4', 'sha256': 'a' * 64, 'license': 'CC-BY', 'attribution': 'Fixture', 'frame_rate': 30.0,
                   'width': 1920, 'height': 1080},
        'tracker': {'name': 'fixture'},
        'tracks': [{'track_id': track_id, 'views': [
            {'view_id': f'v{index}', 'frame_index': 10 * index, 'box': [0, 0, 10, 10], 'crop': f'crops/{track_id}/v{index}.jpg'}
            for index in range(3)]} for track_id in TRACKS],
    }


def predictions(run_id, view_labels, label_space):
    return {'schema_version': 1, 'dataset_id': 'fixture-clip', 'run_id': run_id, 'model': {'name': run_id}, 'label_space': label_space,
            'tracks': {track_id: [{'view_id': f'v{index}', 'label': label, 'score': 0.9} for index, label in enumerate(labels)]
                       for track_id, labels in view_labels.items() if labels}}


def write_labels(path, track_ids=None):
    with Path(path).open('w', newline='', encoding='utf-8') as stream:
        writer = csv.writer(stream)
        writer.writerow(contract.LABEL_COLUMNS)
        for track_id, track in TRACKS.items():
            if track.human is None or (track_ids is not None and track_id not in track_ids):
                continue
            if track.human in ('unresolved', 'not_applicable'):
                writer.writerow([track_id, '', track.human, track.ambiguity_reason, ''])
            else:
                writer.writerow([track_id, track.human, 'reviewed', '', ''])
    return Path(path)


class FixtureTestCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.manifest = manifest()
        self.labels_path = write_labels(self.directory / 'reviewer.csv')
        self.detector = scoring.RunSpecification(
            predictions('detector', {track_id: track.detector_labels for track_id, track in TRACKS.items()}, list(DETECTOR_MAP['labels'])),
            validate_class_map(DETECTOR_MAP, TAXONOMY), 'plurality')
        self.classifier = scoring.RunSpecification(
            predictions('classifier', {track_id: track.classifier_labels for track_id, track in TRACKS.items()},
                        [item['code'] for item in TAXONOMY['classes']]),
            identity_class_map(TAXONOMY), 'plurality')

    def report(self, level, runs=None, labels_path='default'):
        return scoring.build_report(manifest=self.manifest, runs=runs or [self.detector], level=level, taxonomy=TAXONOMY,
                                    labels_path=self.labels_path if labels_path == 'default' else labels_path)

    def score(self, level):
        return self.report(level)['runs'][0]['score']

    def assertRate(self, entry, count, of):
        self.assertEqual((entry['count'], entry['of']), (count, of))
        self.assertEqual(entry['rate'], count / of if of else None)


class StatisticsTests(unittest.TestCase):
    def test_wilson_interval_matches_a_hand_calculation(self):
        low, high = scoring.wilson_interval(8, 10)
        self.assertAlmostEqual(low, 0.490, places=3)
        self.assertAlmostEqual(high, 0.943, places=3)

    def test_wilson_interval_stays_inside_zero_to_one_and_needs_a_trial(self):
        self.assertEqual(scoring.wilson_interval(5, 5)[1], 1.0)
        self.assertEqual(scoring.wilson_interval(0, 5)[0], 0.0)
        self.assertAlmostEqual(scoring.wilson_interval(9, 9)[0], 0.701, places=3)
        self.assertIsNone(scoring.wilson_interval(0, 0))

    def test_a_rate_keeps_its_counts_and_flags_a_small_sample(self):
        self.assertEqual(scoring.rate(0, 0), {'count': 0, 'of': 0, 'rate': None, 'interval_95': None, 'too_few_to_judge': True})
        self.assertTrue(scoring.rate(9, 9)['too_few_to_judge'])
        self.assertFalse(scoring.rate(5, 10)['too_few_to_judge'])

    def test_mcnemar_exact_matches_a_hand_calculation(self):
        self.assertEqual(scoring.mcnemar_exact(1, 6), 0.125)
        self.assertEqual(scoring.mcnemar_exact(6, 1), 0.125)
        self.assertEqual(scoring.mcnemar_exact(0, 5), 0.0625)
        self.assertEqual(scoring.mcnemar_exact(3, 3), 1.0)
        self.assertEqual(scoring.mcnemar_exact(0, 0), 1.0)


class TrackAccountingTests(FixtureTestCase):
    def test_capture_level_scores_every_classified_track(self):
        self.assertEqual(self.report(CAPTURE_LEVEL)['track_accounting'], {
            'manifest_tracks': 15, 'unlabelled': 1, 'unresolved': {'tracks': 1, 'by_ambiguity_reason': {'occlusion': 1}},
            'not_applicable': 2, 'blocked_by_open_question': {}, 'scored': 11})

    def test_a_null_mapping_excludes_the_track_and_names_the_open_question(self):
        accounting = self.report(SEVEN_CLASS)['track_accounting']
        self.assertEqual(accounting['scored'], 9)
        self.assertEqual(accounting['blocked_by_open_question'], {
            'other_vehicles': {'question': 'How are other vehicles reported?', 'tracks': 1, 'capture_classes': {'OTHER': 1}},
            'pickup_class': {'question': 'Is a pickup a car?', 'tracks': 1, 'capture_classes': {'PICKUP': 1}}})
        self.assertEqual(self.report(FOUR_CLASS)['track_accounting']['scored'], 10)

    def test_a_labelled_prefix_scores_only_the_labelled_tracks(self):
        prefix = write_labels(self.directory / 'prefix.csv', track_ids={'t01', 't02', 't03', 't04', 't05'})
        report = self.report(CAPTURE_LEVEL, labels_path=prefix)
        self.assertEqual(report['track_accounting']['unlabelled'], 10)
        self.assertEqual(report['track_accounting']['scored'], 5)
        score = report['runs'][0]['score']
        self.assertRate(score['coverage'], 4, 5)
        self.assertRate(score['accuracy_over_answered'], 3, 4)
        self.assertEqual(report['runs'][0]['decisions']['tracks'], 15)


class CaptureLevelScoreTests(FixtureTestCase):
    def test_headline_counts(self):
        score = self.score(CAPTURE_LEVEL)
        self.assertEqual(score['tracks_scored'], 11)
        self.assertRate(score['coverage'], 6, 11)
        self.assertRate(score['accuracy_over_answered'], 4, 6)
        self.assertRate(score['accuracy_over_all_scored'], 4, 11)
        self.assertTrue(score['accuracy_over_answered']['too_few_to_judge'])
        self.assertFalse(score['accuracy_over_all_scored']['too_few_to_judge'])

    def test_per_class_counts(self):
        per_class = self.score(CAPTURE_LEVEL)['per_class']
        counts = {code: (entry['human_tracks'], entry['called'], entry['correct']) for code, entry in per_class.items()}
        self.assertEqual(counts, {'CAR': (4, 2, 2), 'PICKUP': (1, 0, 0), 'VAN': (3, 2, 1), 'TRUCK_2': (1, 0, 0),
                                  'TRUCK_3': (1, 0, 0), 'OTHER': (1, 1, 1)})
        self.assertRate(per_class['CAR']['precision'], 2, 2)
        self.assertRate(per_class['CAR']['recall'], 2, 4)
        self.assertAlmostEqual(per_class['CAR']['f1'], 2 / 3)
        self.assertRate(per_class['VAN']['precision'], 1, 2)
        self.assertRate(per_class['VAN']['recall'], 1, 3)
        self.assertAlmostEqual(per_class['VAN']['f1'], 0.4)
        self.assertRate(per_class['PICKUP']['precision'], 0, 0)
        self.assertEqual(per_class['PICKUP']['f1'], 0.0)

    def test_confusion_matrix_has_not_a_vehicle_and_undecided_columns(self):
        matrix = self.score(CAPTURE_LEVEL)['confusion_matrix']
        self.assertEqual(matrix['columns'], ['CAR', 'PICKUP', 'VAN', 'TRUCK_2', 'TRUCK_3', 'OTHER', NOT_A_VEHICLE, scoring.UNDECIDED])
        nonzero = {human: {column: count for column, count in row.items() if count} for human, row in matrix['rows'].items()}
        self.assertEqual(nonzero, {
            'CAR': {'CAR': 2, 'VAN': 1, 'undecided': 1}, 'PICKUP': {'undecided': 1},
            'VAN': {'VAN': 1, 'not_a_vehicle': 1, 'undecided': 1}, 'TRUCK_2': {'undecided': 1}, 'TRUCK_3': {'undecided': 1},
            'OTHER': {'OTHER': 1}})

    def test_confusions_are_listed_in_words(self):
        score = self.score(CAPTURE_LEVEL)
        self.assertEqual([entry['in_words'] for entry in score['most_frequent_confusions']], [
            '1 of 4 tracks a human labelled CAR (Car) were called VAN (Van).',
            '1 of 3 tracks a human labelled VAN (Van) were called not a vehicle.'])
        self.assertEqual(score['most_frequent_undecided'][0]['in_words'], '1 of 4 tracks a human labelled CAR (Car) were left undecided.')
        self.assertEqual(len(score['most_frequent_undecided']), 5)

    def test_every_scored_track_keeps_its_human_and_classifier_codes(self):
        outcomes = self.score(CAPTURE_LEVEL)['track_outcomes']
        self.assertEqual(len(outcomes), 11)
        self.assertEqual(outcomes['t03'], {'human': 'CAR', 'classifier': 'VAN'})
        self.assertEqual(outcomes['t07'], {'human': 'TRUCK_2', 'classifier': scoring.UNDECIDED})
        self.assertEqual(outcomes['t15'], {'human': 'VAN', 'classifier': NOT_A_VEHICLE})
        self.assertNotIn('t10', outcomes)

    def test_tracker_errors_are_reported_apart_from_the_score(self):
        self.assertEqual(self.score(CAPTURE_LEVEL)['tracker_errors'],
                         {'tracks': 2, 'called_a_vehicle_class': {'CAR': 1}, 'not_a_vehicle': 1, 'undecided': 0})


class ReportingSchemeScoreTests(FixtureTestCase):
    def test_a_candidate_set_inside_one_code_counts_as_an_answer(self):
        score = self.score(FOUR_CLASS)
        self.assertRate(score['coverage'], 7, 10)
        self.assertRate(score['accuracy_over_answered'], 5, 7)
        self.assertRate(score['accuracy_over_all_scored'], 5, 10)
        counts = {code: (entry['human_tracks'], entry['called'], entry['correct']) for code, entry in score['per_class'].items()}
        self.assertEqual(counts, {'LV': (5, 2, 2), 'MV': (3, 2, 1), 'HV': (2, 2, 2), 'MC': (0, 0, 0)})

    def test_the_same_candidate_set_stays_undecided_in_a_finer_scheme(self):
        score = self.score(SEVEN_CLASS)
        self.assertRate(score['coverage'], 5, 9)
        self.assertRate(score['accuracy_over_answered'], 3, 5)
        self.assertEqual(score['confusion_matrix']['rows']['5'][scoring.UNDECIDED], 1)
        self.assertEqual(score['confusion_matrix']['rows']['6'][scoring.UNDECIDED], 1)

    def test_a_class_that_never_appears_has_counts_and_no_rates(self):
        motorcycle = self.score(FOUR_CLASS)['per_class']['MC']
        self.assertRate(motorcycle['precision'], 0, 0)
        self.assertRate(motorcycle['recall'], 0, 0)
        self.assertIsNone(motorcycle['f1'])
        self.assertEqual(self.score(FOUR_CLASS)['confusion_matrix']['rows']['MC'], dict.fromkeys(
            ['LV', 'MV', 'HV', 'MC', NOT_A_VEHICLE, scoring.UNDECIDED], 0))


class DecisionSummaryTests(FixtureTestCase):
    def test_summarises_every_track_without_labels(self):
        report = self.report(CAPTURE_LEVEL, labels_path=None)
        self.assertIsNone(report['labels'])
        self.assertIsNone(report['track_accounting'])
        self.assertIsNone(report['runs'][0]['score'])
        decisions = report['runs'][0]['decisions']
        self.assertEqual(decisions['tracks'], 15)
        self.assertEqual(decisions['tracks_without_predictions'], 2)
        self.assertEqual(decisions['outcomes'], {CLASSES: 11, NOT_A_VEHICLE: 2, ABSTAINED: 2})
        self.assertEqual(decisions['reasons'], {'classes: most_views': 11, 'not_a_vehicle: most_views': 2, 'abstained: no_views': 2})
        self.assertEqual(decisions['candidate_sets'], {'CAR': 4, 'VAN': 2, 'TRUCK_2 | TRUCK_3': 2, 'PICKUP | VAN': 1, 'CAR | VAN': 1,
                                                       'OTHER': 1})

    def test_reports_the_share_undecided_at_each_level(self):
        levels = self.report(CAPTURE_LEVEL, labels_path=None)['runs'][0]['decisions']['levels']
        self.assertEqual(list(levels), [CAPTURE_LEVEL, FOUR_CLASS, SEVEN_CLASS])
        self.assertRate(levels[CAPTURE_LEVEL]['answered_with_a_class'], 7, 15)
        self.assertRate(levels[CAPTURE_LEVEL]['undecided'], 6, 15)
        self.assertRate(levels[CAPTURE_LEVEL]['not_a_vehicle'], 2, 15)
        self.assertRate(levels[FOUR_CLASS]['answered_with_a_class'], 8, 15)
        self.assertEqual(levels[FOUR_CLASS]['codes'], {'LV': 4, 'MV': 2, 'HV': 2})
        self.assertRate(levels[SEVEN_CLASS]['undecided'], 7, 15)
        self.assertEqual([levels[level]['undecided_only_for_an_open_question'] for level in levels], [0, 1, 1])

    def test_a_run_whose_labels_the_class_map_omits_is_rejected(self):
        self.detector.predictions['label_space'].append('tram')
        with self.assertRaisesRegex(ValueError, 'does not cover: tram'):
            self.report(CAPTURE_LEVEL)

    def test_an_unknown_policy_is_rejected(self):
        unknown = scoring.RunSpecification(self.detector.predictions, self.detector.class_map, 'coin_toss')
        with self.assertRaisesRegex(ValueError, 'Unknown policy'):
            self.report(CAPTURE_LEVEL, runs=[unknown])


class ComparisonTests(FixtureTestCase):
    def test_two_runs_are_paired_on_the_same_tracks(self):
        report = self.report(CAPTURE_LEVEL, runs=[self.detector, self.classifier])
        self.assertRate(report['runs'][1]['score']['accuracy_over_all_scored'], 9, 11)
        self.assertEqual(report['paired_comparison'], {
            'first': 'detector.plurality', 'second': 'classifier.plurality', 'both_right': 3, 'first_right_second_not': 1,
            'second_right_first_not': 6, 'neither_right': 1, 'mcnemar_exact_p_value': 0.125, 'too_few_to_judge': True})

    def test_one_run_or_three_runs_have_no_paired_comparison(self):
        self.assertIsNone(self.report(CAPTURE_LEVEL)['paired_comparison'])
        third = scoring.RunSpecification(self.classifier.predictions, self.classifier.class_map, 'score_weighted')
        self.assertIsNone(self.report(CAPTURE_LEVEL, runs=[self.detector, self.classifier, third])['paired_comparison'])


class TextReportTests(FixtureTestCase):
    def test_every_percentage_sits_beside_its_counts(self):
        text = scoring.render_text(self.report(CAPTURE_LEVEL, runs=[self.detector, self.classifier]))
        self.assertIn('Answered:                 6 of 11 (54.5%, 95% interval 28.0% to 78.7%)', text)
        self.assertIn('Correct, of answered:     4 of 6 (too few to judge)', text)
        self.assertIn('1 of 4 tracks a human labelled CAR (Car) were called VAN (Van).', text)
        self.assertIn('Only classifier.plurality right  6', text)
        self.assertIn('p = 0.125', text)
        self.assertIn('too few to judge which is better', text)
        for line in text.splitlines():
            if '%' in line and 'interval' in line:
                self.assertRegex(line, r'\d+ of \d+ \(\d+\.\d%, 95% interval')

    def test_names_the_open_question_that_blocks_tracks(self):
        text = scoring.render_text(self.report(SEVEN_CLASS))
        self.assertIn('Open question "pickup_class" blocks 1 track(s) (PICKUP 1): Is a pickup a car?', text)

    def test_says_plainly_when_there_are_no_labels(self):
        text = scoring.render_text(self.report(FOUR_CLASS, labels_path=None))
        self.assertIn('No human labels were given, so nothing below is an accuracy figure.', text)
        self.assertNotIn('Correct', text)
        self.assertNotIn('Side by side', text)


class ProductEvidenceTests(unittest.TestCase):
    """The production policy receives each track's stage-one label and each view's stored boxes and overlap."""

    BIKE_BOX = [768, 432, 960, 648]
    BIKE_AND_RIDER_BOX = [729.6, 108, 998.4, 648]

    def setUp(self):
        self.taxonomy = load_capture_taxonomy()
        self.class_map = load_class_map(CLASS_MAP_DIRECTORY / 'uvh26.json', self.taxonomy)
        self.manifest = manifest()
        self.manifest['tracks'] = self.manifest['tracks'][:3]
        for track, observed_label in zip(self.manifest['tracks'], ('car', 'truck', 'motorcycle'), strict=True):
            track['observed_label'] = observed_label
            for view in track['views']:
                view['box'] = self.BIKE_BOX
        rider = {'label': 'Two-wheeler', 'score': 0.6, 'scores': {'Two-wheeler': 0.6, 'Bicycle': 0.5}, 'overlap': 0.2857,
                 'rider_containment': True, 'box': self.BIKE_AND_RIDER_BOX}
        truck = {'label': 'Truck', 'score': 0.9, 'scores': {'Truck': 0.9}, 'overlap': 1.0, 'rider_containment': False, 'box': self.BIKE_BOX}
        self.predictions = {
            'schema_version': 1, 'dataset_id': 'fixture-clip', 'run_id': 'detector', 'model': {'name': 'fixture'},
            'label_space': ['Truck', 'Two-wheeler', 'Bicycle'],
            'tracks': {track_id: [{'view_id': f'v{index}', **entry} for index in range(3)]
                       for track_id, entry in (('t01', truck), ('t02', truck), ('t03', rider))}}
        contract.validate_predictions(self.predictions, contract.validate_manifest(self.manifest))

    def decisions(self, policy):
        run = scoring.RunSpecification(self.predictions, self.class_map, policy)
        return {track_id: (decision.outcome, decision.reason, sorted(decision.candidates))
                for track_id, decision in scoring.decide_tracks(self.manifest, run, self.taxonomy).items()}

    def test_the_stage_one_label_reaches_the_review_flag(self):
        decisions = self.decisions('production')
        self.assertEqual(decisions['t01'], (ABSTAINED, 'car_to_heavy_vehicle', []))
        self.assertEqual(decisions['t02'][:2], (CLASSES, 'consistent_track_votes'))
        self.assertEqual(self.decisions('leader_with_production_thresholds')['t01'][:2], (CLASSES, 'consistent_track_votes'))

    def test_the_stored_boxes_let_rider_containment_separate_a_two_wheeler(self):
        self.assertEqual(self.decisions('production')['t03'], (CLASSES, 'consistent_track_votes', ['MOTORCYCLE']))
        for entry in self.predictions['tracks']['t03']:
            del entry['box']
        self.assertEqual(self.decisions('production')['t03'], (ABSTAINED, 'no_matched_views', []))

    def test_views_reach_the_policy_in_picture_coordinates_with_their_stored_association(self):
        view = scoring.view_predictions(self.manifest, self.manifest['tracks'][2], self.predictions['tracks']['t03'])[1]
        self.assertEqual((view.view_id, view.elapsed_us, view.overlap, view.rider_containment), ('v1', 333_333, 0.2857, True))
        for measured, expected in zip((*view.track_box, *view.detection_box), (0.40, 0.40, 0.50, 0.60, 0.38, 0.10, 0.52, 0.60), strict=True):
            self.assertAlmostEqual(measured, expected)

    def test_a_manifest_without_the_stage_one_label_cannot_use_a_production_policy(self):
        del self.manifest['tracks'][0]['observed_label']
        with self.assertRaisesRegex(ValueError, 't01: A production policy needs the stage-one label'):
            self.decisions('production')

    def test_the_report_names_the_product_policy(self):
        runs = [scoring.RunSpecification(self.predictions, self.class_map, policy) for policy in ('production', 'plurality')]
        report = scoring.build_report(manifest=self.manifest, runs=runs, level=FOUR_CLASS, taxonomy=self.taxonomy)
        self.assertEqual([entry['product_policy_id'] for entry in report['runs']], ['uvh26_revised_matching_v1', None])
        text = scoring.render_text(report)
        self.assertIn('Run detector, policy production (product policy uvh26_revised_matching_v1), class map uvh26', text)
        self.assertIn('    alain-lvmvhv-mc-v1-draft: HV 1, MC 1', text)


class ReportFileTests(FixtureTestCase):
    def test_many_long_run_names_still_make_a_usable_file_name(self):
        runs = [scoring.RunSpecification({**self.classifier.predictions, 'run_id': f'{"long-run-name-" * 4}{number}'},
                                         self.classifier.class_map, 'plurality') for number in range(5)]
        json_path, text_path = scoring.write_report(self.directory, self.report(CAPTURE_LEVEL, runs=runs))
        self.assertRegex(json_path.name, r'^reviewer--capture--5-runs-[0-9a-f]{12}\.json$')
        self.assertEqual(json.loads(json_path.read_text(encoding='utf-8'))['runs'][4]['run_id'], runs[4].predictions['run_id'])
        self.assertTrue(text_path.is_file())


class CommandTests(unittest.TestCase):
    """Runs the command against the real taxonomy, with classes whose mappings are settled."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        taxonomy = load_capture_taxonomy()
        tracks = {'t1': ('CAR', ['CAR', 'CAR']), 't2': ('BUS', ['CAR']), 't3': ('BUS', ['BUS', 'RIGID_TRUCK_2_AXLE'])}
        command_manifest = manifest()
        command_manifest['tracks'] = [track for track in command_manifest['tracks'] if track['track_id'] in ('t01', 't02', 't03')]
        for track, track_id in zip(command_manifest['tracks'], tracks, strict=True):
            track['track_id'] = track_id
        contract.write_manifest(self.directory, command_manifest)
        contract.write_predictions(self.directory, {
            'schema_version': 1, 'dataset_id': 'fixture-clip', 'run_id': 'crop-classifier', 'model': {'name': 'fixture'},
            'label_space': [item['code'] for item in taxonomy['classes']],
            'tracks': {track_id: [{'view_id': f'v{index}', 'label': label, 'score': 0.9} for index, label in enumerate(labels)]
                       for track_id, (_, labels) in tracks.items()}}, command_manifest)
        self.labels_path = self.directory / 'labels' / 'reviewer.csv'
        self.labels_path.parent.mkdir()
        with self.labels_path.open('w', newline='', encoding='utf-8') as stream:
            writer = csv.writer(stream)
            writer.writerow(contract.LABEL_COLUMNS)
            writer.writerows([track_id, human, 'reviewed', '', ''] for track_id, (human, _) in tracks.items())

    def run_command(self, *arguments):
        output = io.StringIO()
        with redirect_stdout(output):
            status = scoring.main(['--dataset', str(self.directory), '--run', 'crop-classifier', '--class-map', 'identity', *arguments])
        return status, output.getvalue()

    def test_writes_json_and_text_beside_the_dataset(self):
        status, printed = self.run_command('--labels', str(self.labels_path), '--policy', 'plurality', '--scheme', FOUR_CLASS)
        self.assertEqual(status, 0)
        stem = f'reviewer--{FOUR_CLASS}--crop-classifier.plurality'
        self.assertEqual(sorted(path.name for path in (self.directory / 'scores').iterdir()), [f'{stem}.json', f'{stem}.txt'])
        report = json.loads((self.directory / 'scores' / f'{stem}.json').read_text(encoding='utf-8'))
        score = report['runs'][0]['score']
        self.assertEqual((score['coverage']['count'], score['accuracy_over_all_scored']['count'], score['tracks_scored']), (3, 2, 3))
        self.assertEqual(score['confusion_matrix']['rows']['HV'], {'LV': 1, 'MV': 0, 'HV': 1, 'MC': 0, 'not_a_vehicle': 0, 'undecided': 0})
        self.assertEqual((self.directory / 'scores' / f'{stem}.txt').read_text(encoding='utf-8') + '\n', printed.split('Written:')[0])

    def test_compares_two_policies_on_one_run(self):
        status, printed = self.run_command('--run', 'crop-classifier', '--labels', str(self.labels_path), '--policy', 'plurality',
                                           '--policy', 'leader_with_production_thresholds', '--scheme', CAPTURE_LEVEL)
        self.assertEqual(status, 0)
        self.assertIn('Paired comparison on the same 3 scored tracks', printed)
        self.assertRegex(printed, r'Only crop-classifier\.plurality right +1\n')
        self.assertRegex(printed, r'Only crop-classifier\.leader_with_production_thresholds right +0\n')

    def test_works_without_labels(self):
        status, printed = self.run_command('--policy', 'plurality', '--scheme', CAPTURE_LEVEL)
        self.assertEqual(status, 0)
        self.assertIn('No human labels were given', printed)
        self.assertTrue((self.directory / 'scores' / 'no-labels--capture--crop-classifier.plurality.json').is_file())

    def test_rejects_a_policy_count_that_matches_neither_one_nor_the_runs(self):
        with self.assertRaisesRegex(ValueError, 'once for every run'):
            self.run_command('--policy', 'plurality', '--policy', 'score_weighted', '--scheme', CAPTURE_LEVEL)


if __name__ == '__main__':
    unittest.main()
