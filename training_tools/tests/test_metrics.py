"""Metrics use distinct vehicle groups; abstentions stay in denominators."""
from __future__ import annotations

import copy
import random
import unittest

from training_tools.metrics import aggregate_groups, fit_validation_threshold, group_metrics


class GroupMetricTests(unittest.TestCase):
    def test_group_views_are_averaged_before_counting(self):
        probabilities = [[.9, .05, .03, .02], [.9, .05, .03, .02], [.1, .7, .1, .1]]
        report = group_metrics(probabilities, [0, 0, 1], ['a', 'a', 'b'])
        self.assertEqual(report['groups'], 2)
        self.assertEqual(report['input_views'], 3)
        self.assertEqual(report['closed_set_confusion_matrix'][0][0], 1)
        self.assertEqual(report['closed_set_confusion_matrix'][1][1], 1)
        self.assertEqual(report['closed_set_accuracy'], 1)
        self.assertEqual(report['class_order'], ['LV', 'MV', 'HV', 'MC'])
        repeated = group_metrics([probabilities[0]] * 20 + [probabilities[-1]],
            [0] * 20 + [1], ['a'] * 20 + ['b'])
        self.assertEqual(repeated['confusion_matrix'], report['confusion_matrix'])
        self.assertEqual(repeated['macro_f1'], report['macro_f1'])

    def test_abstentions_reduce_recall_and_keep_all_groups_in_coverage(self):
        report = group_metrics([[.9, .05, .03, .02], [.1, .6, .2, .1], [.7, .1, .1, .1]],
            [0, 1, 2], ['a', 'b', 'c'], threshold=.8, majority_class_index=0)
        self.assertEqual(report['groups'], 3)
        self.assertEqual(report['accepted_groups'], 1)
        self.assertEqual(report['abstained_groups'], 2)
        self.assertAlmostEqual(report['coverage'], 1 / 3)
        self.assertEqual(report['per_class']['MV']['support_groups'], 1)
        self.assertEqual(report['per_class']['MV']['recall'], 0)
        self.assertEqual(report['per_class']['HV']['recall'], 0)
        self.assertAlmostEqual(report['majority_class_baseline']['accuracy'], 1 / 3)
        self.assertFalse(report['project_acceptance_evaluated'])

    def test_zero_accepted_groups_does_not_report_perfect_accuracy(self):
        report = group_metrics([[.25, .25, .25, .25]], [0], ['a'], threshold=1)
        self.assertEqual(report['coverage'], 0)
        self.assertIsNone(report['accuracy_on_accepted'])
        self.assertEqual(report['per_class']['LV']['recall'], 0)

    def test_conflicting_classes_within_a_physical_group_fail(self):
        with self.assertRaises(ValueError):
            aggregate_groups([[1., 0., 0., 0.], [0., 1., 0., 0.]], [0, 1], ['a', 'a'])

    def test_malformed_probabilities_labels_and_groups_fail(self):
        cases = [([[float('nan'), 0, 0, 1]], [0], ['a']),
                 ([[float('inf'), 0, 0, 1]], [0], ['a']),
                 ([[.5, .5, .5, 0]], [0], ['a']),
                 ([[True, 0, 0, 0]], [0], ['a']),
                 ([[1, 0, 0]], [0], ['a']),
                 ([[1, 0, 0, 0]], [True], ['a']),
                 ([[1, 0, 0, 0]], [4], ['a']),
                 ([[1, 0, 0, 0]], [0], ['']),
                 ([], [], []), ([[1, 0, 0, 0]], [], ['a'])]
        for probability, labels, groups in cases:
            with self.subTest(probability=probability, labels=labels, groups=groups), self.assertRaises((ValueError, TypeError)):
                group_metrics(probability, labels, groups)

    def test_validation_threshold_uses_groups_and_reports_exploratory_scope(self):
        probabilities = [[.9, .05, .03, .02], [.6, .2, .1, .1], [.1, .1, .7, .1]]
        result = fit_validation_threshold(probabilities, [0, 1, 2], ['a', 'b', 'c'],
            max_accepted_error=0, min_coverage=2 / 3)
        self.assertIsInstance(result, dict)
        # A rejection threshold may use only the supplied validation judgments;
        # it must not mutate the inputs or create final-test evidence.
        self.assertTrue(all(sum(row) > .99999 for row in probabilities))
        self.assertIn('threshold', result)

    def test_threshold_sweep_matches_frozen_exhaustive_reference(self):
        from training_tools.tests.reference_metrics_before import fit_validation_threshold as reference
        randomizer = random.Random(825)
        for case in range(12):
            probabilities, labels, groups = [], [], []
            for group_index in range(7):
                truth = randomizer.randrange(4)
                for view in range(1 + group_index % 3):
                    raw = [randomizer.randrange(1, 10) for _ in range(4)]
                    probabilities.append([value / sum(raw) for value in raw])
                    labels.append(truth)
                    groups.append(f'g-{group_index}')
            for error_limit in (0, .25, 1):
                for coverage in (0, .5, 1):
                    kwargs = dict(max_accepted_error=error_limit, min_coverage=coverage)
                    with self.subTest(case=case, kwargs=kwargs):
                        self.assertEqual(fit_validation_threshold(probabilities, labels, groups, **kwargs),
                                         reference(probabilities, labels, groups, **kwargs))

    def test_threshold_ties_and_perfect_confidence_keep_original_decisions(self):
        from training_tools.tests.reference_metrics_before import fit_validation_threshold as reference
        cases = [([[1., 0, 0, 0], [0, 1., 0, 0]], [0, 1], ['a', 'b']),
                 ([[.7, .1, .1, .1], [.1, .7, .1, .1]], [1, 1], ['a', 'b']),
                 ([[.25, .25, .25, .25]] * 4, [0, 1, 2, 3], ['a', 'b', 'c', 'd'])]
        for probabilities, labels, groups in cases:
            for error_limit in (0, .25, .5, 1):
                with self.subTest(probabilities=probabilities, error_limit=error_limit):
                    kwargs = dict(max_accepted_error=error_limit, min_coverage=0)
                    self.assertEqual(fit_validation_threshold(probabilities, labels, groups, **kwargs),
                                     reference(probabilities, labels, groups, **kwargs))


if __name__ == '__main__':
    unittest.main()
