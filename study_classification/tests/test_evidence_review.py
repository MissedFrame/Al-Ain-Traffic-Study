"""CPU-only regression tests for the optional UVH evidence review."""

from dataclasses import replace
from itertools import combinations
import json
import unittest

from study_classification.evidence_review import evaluate, independent_views, summarize
from study_classification.uvh26_matching import TrackMatch, classify_track


TRUCK = TrackMatch('Truck', 'HV', .90, .75)
BUS = TrackMatch('Bus', 'HV', .99, .98)
VAN = TrackMatch('LCV', 'MV', .88, .91)
CAR = TrackMatch('Sedan', 'LV', .86, .92)
SUV = TrackMatch('SUV', 'LV', .95, .9)
BIKE = TrackMatch('Two-wheeler', 'MC', .91, .85)
UNMAPPED = TrackMatch('MUV', None, .94, .88)


def sequence(*views):
    return [(i*200_000, m) for i, m in enumerate(views)]


def review(rows, label='truck', **options):
    return evaluate(rows, label, summarize(rows, label), **options)


class TruckReviewTests(unittest.TestCase):
    def setUp(self):
        self.rows = sequence(TRUCK, VAN, TRUCK, VAN, TRUCK)

    def test_thresholds_inclusive_and_excluded_evidence_auditable(self):
        baseline = summarize(self.rows, 'bus')
        rows = self.rows.copy()
        original = baseline.copy()
        self.assertEqual(baseline['reason'], 'conflicting_study_classes')
        result = evaluate(rows, 'bus', baseline)
        self.assertEqual(result['method'], 'truck_consensus')
        self.assertEqual(result['study_class'], 'HV')
        self.assertEqual(result['reason'], 'consistent_track_votes')
        self.assertEqual(result['supporting_views'], 3)
        self.assertEqual(result['support_span_us'], 800_000)
        self.assertAlmostEqual(result['score'], .90)
        self.assertEqual(result['votes'], {'HV': 3})
        self.assertEqual(result['audit']['original_votes'], {'HV': 3, 'MV': 2})
        self.assertEqual(result['audit']['excluded_raw_labels'], {'LCV': 2})
        self.assertEqual(result['audit']['min_truck_iou'], .75)
        self.assertEqual(result['audit']['min_truck_score'], .90)
        self.assertEqual([w['elapsed_us'] for w in result['audit']['witnesses']], [0, 400_000, 800_000])
        self.assertNotIn('selected_stamps', result)
        self.assertEqual(review(rows, 'bus', include_stamps=True)['selected_stamps'], [0, 400_000, 800_000])
        self.assertEqual(rows, self.rows)
        self.assertEqual(original, baseline)
        json.dumps(result, allow_nan=False)

    def test_no_recovery_on_label_conflicts_or_missing_consistency(self):
        for stable in ('car', 'motorcycle'):
            self.assertEqual(review(self.rows, stable)['study_class'], 'UNKNOWN')
        for consistent in (False, None, 1):
            self.assertEqual(review(self.rows, consistent_heavy=consistent)['method'], 'baseline')
        for competitor in (replace(VAN, confidence=.90, overlap=.36), CAR, BIKE, UNMAPPED):
            # A competing observation can veto even inside the first 200 ms.
            result = review([self.rows[0], (1, competitor), *self.rows[1:]])
            self.assertEqual(result['method'], 'baseline')
            self.assertTrue(result['audit']['competitor_veto'])
            self.assertIsNone(result['score'])

    def test_only_raw_truck_with_overlap_and_confidence_can_support(self):
        for third in (BUS, replace(TRUCK, confidence=.899999), replace(TRUCK, overlap=.749999)):
            candidate = review([*self.rows[:-1], (800_000, third)])
            self.assertEqual(candidate['method'], 'baseline')
            self.assertEqual(candidate['audit']['independent_trucks'], 2)

    def test_three_trucks_must_be_independent_and_span_half_a_second(self):
        rows = sequence(TRUCK, TRUCK, TRUCK, VAN, VAN)
        self.assertEqual(review(rows)['method'], 'baseline')
        short = [*rows[:3], (499_999, TRUCK), *rows[3:]]
        self.assertEqual(review(short)['method'], 'baseline')
        valid = [*rows[:3], (500_000, TRUCK), *rows[3:]]
        self.assertEqual(review(valid)['support_span_us'], 500_000)
        self.assertEqual(review(valid)['method'], 'truck_consensus')
        adjacent = [(i, TRUCK) for i in range(100)] + [(200_000, VAN), (400_000, VAN), (600_000, TRUCK)]
        self.assertEqual(review(adjacent)['method'], 'baseline')

    def test_long_history_keeps_a_compact_proof_and_does_not_hide_early_dissent(self):
        rows = sequence(*([VAN, TRUCK] * 1_000))
        result = review(rows)
        self.assertEqual(result['supporting_views'], 1_000)
        self.assertEqual(len(result['audit']['witnesses']), 3)
        self.assertEqual(result['audit']['excluded_raw_labels'], {'LCV': 1_000})
        rows[0] = (0, replace(VAN, confidence=.95))
        self.assertEqual(review(rows)['method'], 'baseline')

    def test_no_override_of_official_result_even_when_evidence_window_differs(self):
        for label, reason in [('LV', 'consistent_track_votes'), ('MV', 'consistent_track_votes'),
                              ('HV', 'consistent_track_votes'), ('MC', 'consistent_track_votes'),
                              ('UNKNOWN', 'car_to_heavy_vehicle'), ('UNKNOWN', 'motorcycle_family_conflict'),
                              ('UNKNOWN', 'no_matched_views'), ('PENDING', 'conflicting_study_classes')]:
            baseline = dict(study_class=label, reason=reason, supporting_views=7, support_span_us=2_000_000)
            result = evaluate(self.rows, 'truck', baseline)
            self.assertEqual(result['method'], 'baseline')
            for k in baseline:
                self.assertEqual(result[k], baseline[k])


class EndpointTests(unittest.TestCase):
    def test_saved_endpoint_requires_unanimous_independent_votes(self):
        rows = sequence(VAN, CAR, CAR, CAR) + [(700_000, SUV)]
        baseline = summarize(rows, 'car')
        self.assertEqual(baseline['reason'], 'insufficient_support_span')
        self.assertEqual(evaluate(rows, 'car', baseline, unanimous_endpoint=True)['study_class'], 'UNKNOWN')
        self.assertEqual(evaluate(rows, 'car', baseline)['study_class'], 'LV')

    def test_later_same_class_view_replaces_last_and_recomputes_score(self):
        rows = sequence(CAR, CAR, CAR) + [(500_000, SUV)]
        baseline = summarize(rows, 'car')
        self.assertEqual(baseline['reason'], 'insufficient_support_span')
        result = evaluate(rows, 'car', baseline)
        self.assertEqual((result['method'], result['study_class']), ('span_extension', 'LV'))
        self.assertEqual((result['supporting_views'], result['support_span_us']), (3, 500_000))
        self.assertAlmostEqual(result['score'], (.86 + .86 + .95) / 3)
        self.assertEqual(result['audit']['excluded_raw_labels'], {'Sedan': 1})
        self.assertEqual(review(rows, 'car', include_stamps=True)['selected_stamps'], [0, 200_000, 500_000])
        extended = summarize(rows, 'car', extend=True)
        self.assertEqual(extended['study_class'], 'LV')
        self.assertEqual(evaluate(rows, 'car', extended)['method'], 'baseline')

    def test_span_cannot_be_manufactured_or_changed_to_another_class(self):
        rows = sequence(CAR, CAR, CAR)
        for later in ([], [(499_999, CAR)], [(500_000, VAN)], [(510_000, UNMAPPED)]):
            result = review(rows + later, 'car')
            self.assertEqual(result['method'], 'baseline')
            self.assertEqual(result['study_class'], 'UNKNOWN')
        result = review(rows + [(500_000, CAR), (600_000, VAN)], 'car')
        self.assertEqual(result['study_class'], 'UNKNOWN')
        self.assertEqual(result['votes'], {'LV': 3, 'MV': 1})
        self.assertEqual(result['independent_views'], 4)

    def test_motor_family_vetoes_apply_after_extension(self):
        for stable, match in [('car', TRUCK), ('motorcycle', CAR), ('truck', BIKE)]:
            rows = sequence(match, match, match) + [(500_000, match)]
            self.assertEqual(review(rows, stable)['method'], 'baseline')
            self.assertEqual(summarize(rows, stable, extend=True)['study_class'], 'UNKNOWN')
        self.assertEqual(review(sequence(BIKE, BIKE, BIKE) + [(500_000, BIKE)], 'motorcycle')['study_class'], 'MC')

    def test_spacing_and_span_exhaustively_on_small_timelines(self):
        for size in range(8):
            for times in combinations(range(0, 600_001, 100_000), size):
                rows = [(t, CAR) for t in times]
                accepted = any(b-a >= 200_000 and c-b >= 200_000 and c-a >= 500_000
                               for a, b, c in combinations(times, 3))
                self.assertEqual(summarize(rows, 'car')['reason'], classify_track(rows)['reason'])
                self.assertEqual(len(independent_views(rows)), classify_track(rows)['independent_views'])
                self.assertEqual(review(rows, 'car')['study_class'] == 'LV', accepted)

    def test_invalid_evidence_rejected_even_if_too_close_to_vote(self):
        for stamp in (-1, 0, True, .5):
            with self.assertRaises(ValueError):
                review([(0, TRUCK), (stamp, VAN)])
        for invalid in (replace(TRUCK, confidence=float('nan')), replace(TRUCK, overlap=1.1),
                        replace(TRUCK, study_class='MV')):
            with self.assertRaises(ValueError):
                review([(0, TRUCK), (1, invalid)])
        with self.assertRaises(ValueError):
            summarize([(0, CAR)], 'person')
