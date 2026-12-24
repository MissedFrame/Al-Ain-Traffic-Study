"""Each voting policy turns one track's views into a candidate set, a rejection or an abstention."""
from __future__ import annotations

from dataclasses import replace
import random
import unittest

from classifier_benchmark import class_maps, voting
from dataset_tools.capture_classes import load_capture_taxonomy
from study_classification import zero_shot_policy
from study_classification.uvh26_matching import TrackMatch, classify_track

TRUCKS = {'RIGID_TRUCK_2_AXLE', 'RIGID_TRUCK_3_PLUS_AXLE', 'RIGID_TRUCK_AXLES_NOT_VISIBLE', 'ARTICULATED_TRUCK'}
THIRD_OF_A_SECOND_US = 300_000
LEADER = 'leader_with_production_thresholds'


BIKE_BOX = (0.40, 0.40, 0.50, 0.60)
BIKE_AND_RIDER_BOX = (0.38, 0.10, 0.52, 0.60)
BIKE_SHARE_OF_RIDER_BOX = 0.02 / 0.07


def views_of(*labels_and_scores, spacing_us=THIRD_OF_A_SECOND_US, scores=None, **evidence):
    """Build views one after another; a bare label gets a confident score."""
    views = []
    for index, entry in enumerate(labels_and_scores):
        label, score = entry if isinstance(entry, tuple) else (entry, 0.9)
        views.append(voting.ViewPrediction(f'v{index}', index * spacing_us, label, score, (scores or {}).get(index), **evidence))
    return views


def query_views(hypotheses, count=3, spacing_us=THIRD_OF_A_SECOND_US, **evidence):
    """Build views that all carry the same decoder query: several labels scored for one box."""
    leader = max(hypotheses, key=hypotheses.__getitem__)
    return [voting.ViewPrediction(f'v{index}', index * spacing_us, leader, hypotheses[leader], dict(hypotheses), **evidence)
            for index in range(count)]


class PolicyTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.taxonomy = load_capture_taxonomy()
        cls.uvh26 = class_maps.load_class_map(class_maps.CLASS_MAP_DIRECTORY / 'uvh26.json', cls.taxonomy)
        cls.identity = class_maps.identity_class_map(cls.taxonomy)

    def decide(self, policy, views, class_map=None, observed_label='car'):
        return voting.POLICIES[policy](views=views, class_map=class_map or self.uvh26, taxonomy=self.taxonomy,
                                       observed_label=observed_label)

    def four_class(self, decision):
        return class_maps.resolve_candidates(self.taxonomy, level=voting.PRODUCTION_SCHEME, candidates=decision.candidates)

    def assertClasses(self, decision, candidates):
        self.assertEqual((decision.outcome, set(decision.candidates)), (voting.CLASSES, set(candidates)))

    def assertAbstains(self, decision, reason):
        self.assertEqual((decision.outcome, decision.candidates, decision.reason), (voting.ABSTAINED, frozenset(), reason))


class LeaderWithProductionThresholdsTests(PolicyTestCase):
    def test_every_detector_label_votes_for_the_study_class_production_gives_it(self):
        production_map = voting.matching_policy()['class_map']
        for label in self.uvh26.candidates_by_label_key:
            with self.subTest(label=label):
                self.assertEqual(voting.production_study_class(label, self.uvh26, self.taxonomy), production_map.get(label))

    def test_a_label_production_does_not_know_votes_through_its_capture_candidates(self):
        self.assertEqual(voting.production_study_class('PICKUP', self.identity, self.taxonomy), 'LV')
        self.assertIsNone(voting.production_study_class('OTHER', self.identity, self.taxonomy))

    def test_three_separated_agreeing_views_decide(self):
        decision = self.decide(LEADER, views_of('Hatchback', 'Sedan', 'SUV'))
        self.assertClasses(decision, {'CAR'})
        self.assertEqual(decision.reason, 'consistent_track_votes')

    def test_gives_the_same_study_class_as_classify_track(self):
        for labels in (('hatchback', 'sedan', 'suv'), ('van', 'lcv', 'minibus'), ('bus', 'truck', 'truck', 'sedan'),
                       ('twowheeler', 'twowheeler', 'twowheeler'), ('sedan', 'sedan', 'bus', 'bus'), ('muv', 'muv', 'muv')):
            production_map = voting.matching_policy()['class_map']
            expected = classify_track((index * THIRD_OF_A_SECOND_US, TrackMatch(label, production_map.get(label), 0.9, 1.0))
                                      for index, label in enumerate(labels))
            decision = self.decide(LEADER, views_of(*labels))
            with self.subTest(labels=labels):
                self.assertEqual(decision.reason, expected['reason'])
                self.assertEqual(self.four_class(decision) or 'UNKNOWN', expected['study_class'])

    def test_a_truck_is_heavy_without_an_axle_count(self):
        decision = self.decide(LEADER, views_of('truck', 'truck', 'truck'))
        self.assertClasses(decision, TRUCKS)
        self.assertEqual(self.four_class(decision), 'HV')

    def test_keeps_the_production_answer_for_a_label_the_capture_map_leaves_open(self):
        decision = self.decide(LEADER, views_of('lcv', 'lcv', 'lcv'))
        self.assertClasses(decision, {'VAN'})
        self.assertEqual(self.four_class(decision), 'MV')

    def test_medium_vehicle_votes_from_different_labels_stay_several_capture_classes(self):
        self.assertClasses(self.decide(LEADER, views_of('van', 'lcv', 'minibus')), {'VAN', 'MINIBUS'})

    def test_abstains_below_three_independent_views(self):
        self.assertAbstains(self.decide(LEADER, views_of('sedan', 'sedan')), 'insufficient_independent_views')
        crowded = views_of('sedan', 'sedan', 'sedan', spacing_us=100_000)
        self.assertAbstains(self.decide(LEADER, crowded), 'insufficient_independent_views')

    def test_abstains_when_agreeing_views_span_less_than_half_a_second(self):
        self.assertAbstains(self.decide(LEADER, views_of('sedan', 'sedan', 'sedan', spacing_us=200_000)),
                            'insufficient_support_span')

    def test_ignores_views_below_the_production_score_floor(self):
        self.assertAbstains(self.decide(LEADER, views_of('sedan', 'sedan', ('sedan', 0.34))),
                            'insufficient_independent_views')
        self.assertClasses(self.decide(LEADER, views_of('sedan', 'sedan', ('sedan', 0.35))), {'CAR'})

    def test_abstains_on_conflict_unmapped_labels_and_no_views(self):
        self.assertAbstains(self.decide(LEADER, views_of('sedan', 'sedan', 'bus', 'bus')), 'conflicting_study_classes')
        self.assertAbstains(self.decide(LEADER, views_of('muv', 'muv', 'muv')), 'unmapped_vehicle_type')
        self.assertAbstains(self.decide(LEADER, []), 'no_matched_views')

    def test_unmapped_views_dilute_agreement_as_they_do_in_production(self):
        self.assertAbstains(self.decide(LEADER, views_of('sedan', 'sedan', 'sedan', 'muv', 'muv')), 'insufficient_agreeing_views')

    def test_votes_at_the_four_class_level_for_a_run_in_capture_classes(self):
        decision = self.decide(LEADER, views_of('CAR', 'CAR', 'PICKUP'), self.identity)
        self.assertClasses(decision, {'CAR', 'PICKUP'})
        self.assertEqual(self.four_class(decision), 'LV')
        self.assertAbstains(self.decide(LEADER, views_of('OTHER', 'OTHER', 'OTHER'), self.identity), 'unmapped_vehicle_type')

    def test_votes_the_leader_of_a_query_whatever_else_the_query_holds_and_ignores_the_stage_one_label(self):
        contested = query_views({'Truck': 0.60, 'Hatchback': 0.55})
        self.assertEqual(self.four_class(self.decide(LEADER, contested, observed_label='car')), 'HV')
        self.assertEqual(self.four_class(self.decide(LEADER, contested, observed_label=None)), 'HV')

    def test_rejects_two_views_of_one_frame(self):
        with self.assertRaisesRegex(ValueError, 'unique'):
            self.decide(LEADER, views_of('sedan', 'sedan', 'sedan', spacing_us=0))


class QueryContestTests(PolicyTestCase):
    """One view: which label of a decoder query, if any, the product lets vote."""

    def matched(self, hypotheses, detections_of, **evidence):
        match = voting.product_match(query_views(hypotheses, count=1, **evidence)[0], detections_of)
        return None if match is None else (match.raw_label, match.study_class)

    def assertContest(self, hypotheses, *, plain, query_aware, revised):
        outcomes = [self.matched(hypotheses, detections_of)
                    for detections_of in (voting.plain_detections, voting.query_aware_detections, voting.revised_detections)]
        self.assertEqual(outcomes, [plain, query_aware, revised])

    def test_a_single_label_above_the_score_floor_votes_in_every_mode(self):
        hatchback = ('Hatchback', 'LV')
        self.assertContest({'Hatchback': 0.80}, plain=hatchback, query_aware=hatchback, revised=hatchback)
        self.assertContest({'Hatchback': 0.80, 'Bus': 0.34}, plain=hatchback, query_aware=hatchback, revised=hatchback)
        self.assertContest({'Hatchback': 0.34}, plain=None, query_aware=None, revised=None)

    def test_two_labels_of_one_study_class_vote_once_the_policy_is_query_aware(self):
        hatchback = ('Hatchback', 'LV')
        self.assertContest({'Hatchback': 0.60, 'Sedan': 0.50}, plain=None, query_aware=hatchback, revised=hatchback)

    def test_revised_matching_resolves_a_strong_well_separated_leader(self):
        hatchback = ('Hatchback', 'LV')
        self.assertContest({'Hatchback': 0.80, 'Bus': 0.50}, plain=None, query_aware=None, revised=hatchback)
        self.assertContest({'Hatchback': 0.65, 'Bus': 0.45}, plain=None, query_aware=None, revised=hatchback)

    def test_revised_matching_abstains_on_a_narrow_margin_or_a_weak_leader(self):
        self.assertContest({'Hatchback': 0.80, 'Bus': 0.65}, plain=None, query_aware=None, revised=None)
        self.assertContest({'Hatchback': 0.64, 'Bus': 0.36}, plain=None, query_aware=None, revised=None)

    def test_a_label_the_product_does_not_map_counts_as_a_rival_class(self):
        hatchback = ('Hatchback', 'LV')
        self.assertContest({'Hatchback': 0.80, 'MUV': 0.50}, plain=None, query_aware=None, revised=hatchback)
        self.assertContest({'Hatchback': 0.80, 'MUV': 0.70}, plain=None, query_aware=None, revised=None)
        self.assertContest({'MUV': 0.90, 'Hatchback': 0.40}, plain=None, query_aware=None, revised=None)
        self.assertContest({'MUV': 0.90}, plain=('MUV', None), query_aware=('MUV', None), revised=('MUV', None))

    def test_the_margin_is_measured_against_the_strongest_rival_class_not_a_same_class_label(self):
        hatchback = ('Hatchback', 'LV')
        self.assertContest({'Hatchback': 0.80, 'Sedan': 0.75, 'Bus': 0.50}, plain=None, query_aware=None, revised=hatchback)


class StoredAssociationTests(PolicyTestCase):
    """The stored boxes, overlap and rider containment reach classify_track as the product computed them."""

    def match(self, hypotheses, **evidence):
        return voting.product_match(query_views(hypotheses, count=1, **evidence)[0], voting.revised_detections)

    def test_without_stored_evidence_the_view_overlaps_fully(self):
        match = self.match({'Hatchback': 0.80})
        self.assertEqual((match.overlap, match.rider_containment, match.confidence), (1.0, False, 0.80))

    def test_the_stored_overlap_replaces_the_recomputed_one(self):
        match = self.match({'Hatchback': 0.80}, overlap=0.42, rider_containment=False)
        self.assertEqual((match.overlap, match.rider_containment), (0.42, False))

    def test_a_rider_box_around_the_bike_matches_only_a_two_wheeler(self):
        boxes = {'track_box': BIKE_BOX, 'detection_box': BIKE_AND_RIDER_BOX}
        match = self.match({'Two-wheeler': 0.80}, **boxes)
        self.assertAlmostEqual(match.overlap, BIKE_SHARE_OF_RIDER_BOX)
        self.assertTrue(match.rider_containment)
        self.assertIsNone(self.match({'Hatchback': 0.80}, **boxes))

    def test_stored_rider_containment_is_kept_with_its_stored_overlap(self):
        match = self.match({'Two-wheeler': 0.80}, track_box=BIKE_BOX, detection_box=BIKE_AND_RIDER_BOX, overlap=0.29,
                           rider_containment=True)
        self.assertEqual((match.study_class, match.overlap, match.rider_containment), ('MC', 0.29, True))

    def test_rider_containment_separates_a_two_wheeler_from_an_unresolved_rival_label(self):
        contested = {'Two-wheeler': 0.60, 'Bicycle': 0.50}
        self.assertIsNone(self.match(contested))
        match = self.match(contested, track_box=BIKE_BOX, detection_box=BIKE_AND_RIDER_BOX)
        self.assertEqual((match.raw_label, match.study_class, match.rider_containment), ('Two-wheeler', 'MC', True))

    def test_rider_contained_views_decide_a_motorcycle(self):
        views = query_views({'Two-wheeler': 0.60, 'Bicycle': 0.50}, track_box=BIKE_BOX, detection_box=BIKE_AND_RIDER_BOX,
                            overlap=BIKE_SHARE_OF_RIDER_BOX, rider_containment=True)
        self.assertClasses(self.decide('production', views, observed_label='motorcycle'), {'MOTORCYCLE'})

    def test_an_overlap_the_product_would_not_have_accepted_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'valid track association'):
            self.decide('production', views_of('Sedan', 'Sedan', 'Sedan', overlap=0.20, rider_containment=False))


class ProductionPolicyTests(PolicyTestCase):
    def test_names_the_product_policy_each_one_replays(self):
        self.assertEqual(voting.PRODUCT_POLICY_IDS, {
            'production': 'uvh26_revised_matching_v1', 'production_query_aware': 'uvh26_query_aware_v1',
            'production_plain': 'uvh26_saved_track_v1', 'production_live': 'uvh26_live_query_aware_v3'})

    def test_uncontested_views_decide_in_every_mode(self):
        for policy in voting.PRODUCT_POLICY_IDS:
            decision = self.decide(policy, views_of('Hatchback', 'Sedan', 'SUV'))
            with self.subTest(policy=policy):
                self.assertClasses(decision, {'CAR'})
                self.assertEqual(decision.reason, 'consistent_track_votes')

    def test_a_resolved_query_votes_only_under_revised_matching(self):
        views = query_views({'Hatchback': 0.80, 'Bus': 0.50})
        self.assertClasses(self.decide('production', views), {'CAR'})
        self.assertClasses(self.decide('production_live', views), {'CAR'})
        self.assertAbstains(self.decide('production_query_aware', views), 'no_matched_views')
        self.assertAbstains(self.decide('production_plain', views), 'no_matched_views')
        self.assertClasses(self.decide(LEADER, views), {'CAR'})

    def test_an_unresolved_query_does_not_vote_where_the_leader_policy_votes_it(self):
        views = query_views({'Truck': 0.60, 'Hatchback': 0.55})
        self.assertAbstains(self.decide('production', views, observed_label='truck'), 'no_matched_views')
        self.assertClasses(self.decide(LEADER, views), TRUCKS)

    def test_unresolved_views_leave_too_few_views_to_decide(self):
        views = [*views_of('Sedan', 'Sedan'), *query_views({'Sedan': 0.60, 'Bus': 0.55}, count=4)[2:]]
        self.assertAbstains(self.decide('production', views), 'insufficient_independent_views')
        self.assertClasses(self.decide(LEADER, views), {'CAR'})

    def test_same_class_labels_vote_once_the_policy_is_query_aware(self):
        views = query_views({'Hatchback': 0.60, 'Sedan': 0.50})
        self.assertClasses(self.decide('production', views), {'CAR'})
        self.assertClasses(self.decide('production_query_aware', views), {'CAR'})
        self.assertAbstains(self.decide('production_plain', views), 'no_matched_views')

    def test_keeps_the_product_answer_for_a_label_the_capture_map_leaves_open(self):
        decision = self.decide('production', views_of('LCV', 'LCV', 'LCV'), observed_label='truck')
        self.assertClasses(decision, {'VAN'})
        self.assertEqual(self.four_class(decision), 'MV')

    def test_the_review_flag_withholds_a_heavy_class_from_a_stage_one_car(self):
        trucks = views_of('Truck', 'Truck', 'Truck')
        for policy in voting.PRODUCT_POLICY_IDS:
            with self.subTest(policy=policy):
                self.assertAbstains(self.decide(policy, trucks, observed_label='car'), 'car_to_heavy_vehicle')
                self.assertClasses(self.decide(policy, trucks, observed_label='truck'), TRUCKS)
                self.assertClasses(self.decide(policy, trucks, observed_label='bus'), TRUCKS)

    def test_the_review_flag_withholds_a_motorcycle_family_disagreement(self):
        for policy in voting.PRODUCT_POLICY_IDS:
            with self.subTest(policy=policy):
                self.assertAbstains(self.decide(policy, views_of('Two-wheeler', 'Two-wheeler', 'Two-wheeler'), observed_label='car'),
                                    'motorcycle_family_conflict')
                self.assertAbstains(self.decide(policy, views_of('Sedan', 'Sedan', 'Sedan'), observed_label='motorcycle'),
                                    'motorcycle_family_conflict')
                self.assertClasses(self.decide(policy, views_of('Two-wheeler', 'Two-wheeler', 'Two-wheeler'),
                                               observed_label='motorcycle'), {'MOTORCYCLE'})

    def test_the_review_flag_leaves_an_undecided_track_with_its_own_reason(self):
        self.assertAbstains(self.decide('production', views_of('Truck', 'Truck'), observed_label='car'), 'insufficient_independent_views')

    def test_a_track_stage_one_did_not_call_a_motor_vehicle_is_not_classified(self):
        self.assertAbstains(self.decide('production', views_of('Sedan', 'Sedan', 'Sedan'), observed_label='person'),
                            'not_a_stage_one_motor_track')

    def test_needs_the_stage_one_label(self):
        with self.assertRaisesRegex(ValueError, 'stage-one label'):
            self.decide('production', views_of('Sedan', 'Sedan', 'Sedan'), observed_label=None)

    def test_refuses_a_label_space_the_product_map_reads_differently(self):
        with self.assertRaisesRegex(ValueError, 'differs from the identity class map on: articulatedtruck, car, .*leader_with_production_thresholds'):
            self.decide('production', views_of('CAR', 'CAR', 'CAR'), self.identity)

    def test_no_views_abstain_as_the_product_does(self):
        for policy in voting.PRODUCT_POLICY_IDS:
            self.assertAbstains(self.decide(policy, []), 'no_matched_views')

    def test_only_the_live_vote_extends_a_short_span_with_a_later_same_class_view(self):
        times_us = (0, 200_000, 400_000, 520_000)
        views = [voting.ViewPrediction(f'v{index}', elapsed_us, 'Sedan', 0.9) for index, elapsed_us in enumerate(times_us)]
        self.assertAbstains(self.decide('production', views), 'insufficient_support_span')
        self.assertClasses(self.decide('production_live', views), {'CAR'})
        self.assertAbstains(self.decide('production_live', views[:3]), 'insufficient_support_span')

    def test_the_live_vote_does_not_extend_with_a_view_of_another_class(self):
        times_us = (0, 200_000, 400_000, 520_000)
        labels = ('Sedan', 'Sedan', 'Sedan', 'Bus')
        views = [voting.ViewPrediction(f'v{index}', elapsed_us, label, 0.9)
                 for index, (elapsed_us, label) in enumerate(zip(times_us, labels, strict=True))]
        self.assertAbstains(self.decide('production_live', views), 'insufficient_support_span')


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


class VehicleFloorPolicyTests(PolicyTestCase):
    def floor(self, *scores):
        return self.decide('score_weighted_with_vehicle_floor', views_of(*(('CAR', score) for score in scores)), self.identity)

    def test_a_track_no_class_describes_is_not_a_vehicle(self):
        decision = self.floor(0.001, 0.004, 0.0004)
        self.assertEqual((decision.outcome, decision.reason), (voting.NOT_A_VEHICLE, 'typical_view_below_vehicle_floor'))

    def test_one_passing_vehicle_does_not_rescue_a_track_of_road_surface(self):
        self.assertEqual(self.floor(0.001, 0.96, 0.002, 0.003, 0.001).outcome, voting.NOT_A_VEHICLE)

    def test_a_weakly_scored_vehicle_keeps_its_class(self):
        self.assertClasses(self.floor(0.14, 0.02, 0.18), {'CAR'})

    def test_the_floor_itself_counts_as_a_vehicle(self):
        self.assertClasses(self.floor(voting.VEHICLE_SCORE_FLOOR, voting.VEHICLE_SCORE_FLOOR), {'CAR'})

    def test_above_the_floor_it_decides_as_score_weighted_does(self):
        views = views_of(('sedan', 0.4), ('sedan', 0.4), ('bus', 0.9))
        self.assertEqual(self.decide('score_weighted_with_vehicle_floor', views), self.decide('score_weighted', views))

    def test_no_views_abstain(self):
        self.assertAbstains(self.decide('score_weighted_with_vehicle_floor', []), 'no_views')

    def test_a_vehicle_seen_mostly_from_afar_keeps_its_class(self):
        views = [replace(view, track_box=(0.5, 0.5, 0.5 + side, 0.5 + side))
                 for view, side in zip(views_of(('CAR', 0.004), ('CAR', 0.003), ('CAR', 0.004), ('CAR', 0.8), ('CAR', 0.7)),
                                       (0.01, 0.02, 0.03, 0.2, 0.3))]
        self.assertClasses(self.decide('score_weighted_with_vehicle_floor', views, self.identity), {'CAR'})

    def test_the_product_reaches_the_same_study_class_from_the_same_view_scores(self):
        generator = random.Random(7)
        capture_codes = [item['code'] for item in self.taxonomy['classes']]
        for _ in range(500):
            view_scores = [{code: generator.choice((0.001, 0.01, 0.03, 0.2, 0.6, 0.9)) for code in capture_codes}
                           for _ in range(generator.randint(1, 6))]
            sides = [generator.choice((0.02, 0.05, 0.1, 0.3)) for _ in view_scores]
            leaders = [max(scores.items(), key=lambda item: item[1]) for scores in view_scores]
            views = [replace(view, track_box=(0.5, 0.5, 0.5 + side, 0.5 + side)) for view, side in zip(views_of(*leaders), sides)]
            decision = self.decide('score_weighted_with_vehicle_floor', views, self.identity)
            with self.subTest(leaders=leaders, sides=sides):
                self.assertEqual(zero_shot_policy.decide(view_scores, [side * side for side in sides])['study_class'],
                                 self.four_class(decision) or zero_shot_policy.UNDECIDED)


class RegistryTests(unittest.TestCase):
    def test_policies_are_registered_under_their_own_names(self):
        self.assertEqual(list(voting.POLICIES), [
            'production', 'production_query_aware', 'production_plain', 'production_live', 'leader_with_production_thresholds',
            'plurality', 'supported_plurality', 'score_weighted', 'score_distribution', 'score_weighted_with_vehicle_floor'])
        for name, policy in voting.POLICIES.items():
            self.assertEqual(policy.__name__, name)


if __name__ == '__main__':
    unittest.main()
