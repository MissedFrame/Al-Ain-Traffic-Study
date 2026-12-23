"""Each voting policy turns one track's views into a candidate set, a rejection or an abstention."""
from __future__ import annotations

import unittest

from classifier_benchmark import class_maps, voting
from dataset_tools.capture_classes import load_capture_taxonomy
from study_classification.uvh26_matching import TrackMatch, classify_track

TRUCKS = {'RIGID_TRUCK_2_AXLE', 'RIGID_TRUCK_3_PLUS_AXLE', 'RIGID_TRUCK_AXLES_NOT_VISIBLE', 'ARTICULATED_TRUCK'}
THIRD_OF_A_SECOND_US = 300_000


def views_of(*labels_and_scores, spacing_us=THIRD_OF_A_SECOND_US, scores=None):
    """Build views one after another; a bare label gets a confident score."""
    views = []
    for index, entry in enumerate(labels_and_scores):
        label, score = entry if isinstance(entry, tuple) else (entry, 0.9)
        views.append(voting.ViewPrediction(f'v{index}', index * spacing_us, label, score, (scores or {}).get(index)))
    return views


class PolicyTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.taxonomy = load_capture_taxonomy()
        cls.uvh26 = class_maps.load_class_map(class_maps.CLASS_MAP_DIRECTORY / 'uvh26.json', cls.taxonomy)
        cls.identity = class_maps.identity_class_map(cls.taxonomy)

    def decide(self, policy, views, class_map=None):
        return voting.POLICIES[policy](views=views, class_map=class_map or self.uvh26, taxonomy=self.taxonomy)

    def assertClasses(self, decision, candidates):
        self.assertEqual((decision.outcome, set(decision.candidates)), (voting.CLASSES, set(candidates)))

    def assertAbstains(self, decision, reason):
        self.assertEqual((decision.outcome, decision.candidates, decision.reason), (voting.ABSTAINED, frozenset(), reason))


class ProductionPolicyTests(PolicyTestCase):
    def four_class(self, decision):
        return class_maps.resolve_candidates(self.taxonomy, level=voting.PRODUCTION_SCHEME, candidates=decision.candidates)

    def test_every_detector_label_votes_for_the_study_class_production_gives_it(self):
        production_map = voting.matching_policy()['class_map']
        for label in self.uvh26.candidates_by_label_key:
            with self.subTest(label=label):
                self.assertEqual(voting.production_study_class(label, self.uvh26, self.taxonomy), production_map.get(label))

    def test_a_label_production_does_not_know_votes_through_its_capture_candidates(self):
        self.assertEqual(voting.production_study_class('PICKUP', self.identity, self.taxonomy), 'LV')
        self.assertIsNone(voting.production_study_class('OTHER', self.identity, self.taxonomy))

    def test_three_separated_agreeing_views_decide(self):
        decision = self.decide('production', views_of('Hatchback', 'Sedan', 'SUV'))
        self.assertClasses(decision, {'CAR'})
        self.assertEqual(decision.reason, 'consistent_track_votes')

    def test_gives_the_same_study_class_as_classify_track(self):
        for labels in (('hatchback', 'sedan', 'suv'), ('van', 'lcv', 'minibus'), ('bus', 'truck', 'truck', 'sedan'),
                       ('twowheeler', 'twowheeler', 'twowheeler'), ('sedan', 'sedan', 'bus', 'bus'), ('muv', 'muv', 'muv')):
            production_map = voting.matching_policy()['class_map']
            expected = classify_track((index * THIRD_OF_A_SECOND_US, TrackMatch(label, production_map.get(label), 0.9, 1.0))
                                      for index, label in enumerate(labels))
            decision = self.decide('production', views_of(*labels))
            with self.subTest(labels=labels):
                self.assertEqual(decision.reason, expected['reason'])
                self.assertEqual(self.four_class(decision) or 'UNKNOWN', expected['study_class'])

    def test_a_truck_is_heavy_without_an_axle_count(self):
        decision = self.decide('production', views_of('truck', 'truck', 'truck'))
        self.assertClasses(decision, TRUCKS)
        self.assertEqual(self.four_class(decision), 'HV')

    def test_keeps_the_production_answer_for_a_label_the_capture_map_leaves_open(self):
        decision = self.decide('production', views_of('lcv', 'lcv', 'lcv'))
        self.assertClasses(decision, {'VAN'})
        self.assertEqual(self.four_class(decision), 'MV')

    def test_medium_vehicle_votes_from_different_labels_stay_several_capture_classes(self):
        self.assertClasses(self.decide('production', views_of('van', 'lcv', 'minibus')), {'VAN', 'MINIBUS'})

    def test_abstains_below_three_independent_views(self):
        self.assertAbstains(self.decide('production', views_of('sedan', 'sedan')), 'insufficient_independent_views')
        crowded = views_of('sedan', 'sedan', 'sedan', spacing_us=100_000)
        self.assertAbstains(self.decide('production', crowded), 'insufficient_independent_views')

    def test_abstains_when_agreeing_views_span_less_than_half_a_second(self):
        self.assertAbstains(self.decide('production', views_of('sedan', 'sedan', 'sedan', spacing_us=200_000)),
                            'insufficient_support_span')

    def test_ignores_views_below_the_production_score_floor(self):
        self.assertAbstains(self.decide('production', views_of('sedan', 'sedan', ('sedan', 0.34))),
                            'insufficient_independent_views')
        self.assertClasses(self.decide('production', views_of('sedan', 'sedan', ('sedan', 0.35))), {'CAR'})

    def test_abstains_on_conflict_unmapped_labels_and_no_views(self):
        self.assertAbstains(self.decide('production', views_of('sedan', 'sedan', 'bus', 'bus')), 'conflicting_study_classes')
        self.assertAbstains(self.decide('production', views_of('muv', 'muv', 'muv')), 'unmapped_vehicle_type')
        self.assertAbstains(self.decide('production', []), 'no_matched_views')

    def test_unmapped_views_dilute_agreement_as_they_do_in_production(self):
        self.assertAbstains(self.decide('production', views_of('sedan', 'sedan', 'sedan', 'muv', 'muv')), 'insufficient_agreeing_views')

    def test_votes_at_the_four_class_level_for_a_run_in_capture_classes(self):
        decision = self.decide('production', views_of('CAR', 'CAR', 'PICKUP'), self.identity)
        self.assertClasses(decision, {'CAR', 'PICKUP'})
        self.assertEqual(self.four_class(decision), 'LV')
        self.assertAbstains(self.decide('production', views_of('OTHER', 'OTHER', 'OTHER'), self.identity), 'unmapped_vehicle_type')

    def test_rejects_two_views_of_one_frame(self):
        with self.assertRaisesRegex(ValueError, 'unique'):
            self.decide('production', views_of('sedan', 'sedan', 'sedan', spacing_us=0))


class PluralityPolicyTests(PolicyTestCase):
    def test_overlapping_candidate_sets_narrow_the_decision(self):
        self.assertClasses(self.decide('plurality', views_of('truck', 'truck', 'lcv')),
                           {'RIGID_TRUCK_2_AXLE', 'RIGID_TRUCK_AXLES_NOT_VISIBLE'})
        self.assertClasses(self.decide('plurality', views_of('lcv', 'van')), {'VAN'})

    def test_a_single_ambiguous_view_keeps_all_its_candidates(self):
        self.assertClasses(self.decide('plurality', views_of('truck')), TRUCKS)

    def test_a_tie_keeps_both_sides_as_candidates(self):
        self.assertClasses(self.decide('plurality', views_of('sedan', 'bus')), {'CAR', 'BUS'})

    def test_most_views_saying_not_a_vehicle_reject_the_track(self):
        decision = self.decide('plurality', views_of('bicycle', 'bicycle', 'sedan'))
        self.assertEqual((decision.outcome, decision.candidates), (voting.NOT_A_VEHICLE, frozenset()))

    def test_a_tie_with_not_a_vehicle_abstains(self):
        self.assertAbstains(self.decide('plurality', views_of('bicycle', 'sedan')), 'tie_with_not_a_vehicle')

    def test_no_views_abstain(self):
        for policy in ('plurality', 'supported_plurality', 'score_weighted', 'score_distribution'):
            self.assertAbstains(self.decide(policy, []), 'no_views')


class SupportedPluralityPolicyTests(PolicyTestCase):
    def test_needs_three_agreeing_views(self):
        self.assertClasses(self.decide('supported_plurality', views_of('sedan', 'suv', 'hatchback')), {'CAR'})
        self.assertAbstains(self.decide('supported_plurality', views_of('sedan', 'sedan')), 'insufficient_agreeing_views')

    def test_needs_two_thirds_of_the_views_to_agree(self):
        self.assertAbstains(self.decide('supported_plurality', views_of('sedan', 'sedan', 'sedan', 'bus', 'bus')),
                            'insufficient_agreement')
        self.assertClasses(self.decide('supported_plurality', views_of('sedan', 'sedan', 'sedan', 'sedan', 'bus', 'bus')), {'CAR'})


class ScorePolicyTests(PolicyTestCase):
    def test_one_confident_view_outweighs_two_weak_ones(self):
        views = views_of(('sedan', 0.4), ('sedan', 0.4), ('bus', 0.9))
        self.assertClasses(self.decide('plurality', views), {'CAR'})
        self.assertClasses(self.decide('score_weighted', views), {'BUS'})

    def test_runner_up_scores_can_carry_a_class_no_view_ranked_first(self):
        views = views_of(('sedan', 0.5), ('bus', 0.55), scores={0: {'sedan': 0.5, 'van': 0.45}, 1: {'bus': 0.55, 'van': 0.4}})
        self.assertClasses(self.decide('plurality', views), {'CAR', 'BUS'})
        self.assertClasses(self.decide('score_weighted', views), {'BUS'})
        self.assertClasses(self.decide('score_distribution', views), {'VAN'})

    def test_score_distribution_falls_back_to_the_top_label(self):
        views = views_of(('sedan', 0.4), ('sedan', 0.4), ('bus', 0.9))
        self.assertEqual(self.decide('score_distribution', views).candidates, self.decide('score_weighted', views).candidates)

    def test_views_with_zero_score_abstain(self):
        self.assertAbstains(self.decide('score_weighted', views_of(('sedan', 0.0), ('bus', 0))), 'no_positive_score')


class RegistryTests(unittest.TestCase):
    def test_policies_are_registered_under_their_own_names(self):
        self.assertEqual(list(voting.POLICIES), ['production', 'plurality', 'supported_plurality', 'score_weighted', 'score_distribution'])
        for name, policy in voting.POLICIES.items():
            self.assertEqual(policy.__name__, name)


if __name__ == '__main__':
    unittest.main()
