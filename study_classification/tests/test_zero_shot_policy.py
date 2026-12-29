"""Tests for the view choice and the track decision of the zero-shot recording classifier."""
from dataclasses import replace
import math
import random
import unittest
from unittest.mock import patch

from dataset_tools.capture_classes import load_capture_taxonomy
from study_classification import CLASS_ORDER, zero_shot_head, zero_shot_policy as policy

WIDTH, HEIGHT = 1920, 1080
CAPTURE_CODES = [item['code'] for item in load_capture_taxonomy()['classes']]
ARTICULATED, RIGID, THREE_WHEELER = 'ARTICULATED_TRUCK', 'RIGID_TRUCK_AXLES_NOT_VISIBLE', 'THREE_WHEELER'
TRUCK_ANSWERS = (ARTICULATED, RIGID, 'VAN', 'BUS')
READABLE, TOO_SMALL = (120, 60), (40, 30)
HEAD_CLASSES = ['BUS', 'CAR', zero_shot_head.NOT_A_VEHICLE, 'OTHER', 'PICKUP', THREE_WHEELER, 'VAN']
HEAD_ANSWERS = ['BUS', 'CAR', 'OTHER', 'PICKUP', 'VAN']


def scores(**given):
    return {code: given.get(code, 0.001) for code in CAPTURE_CODES}


def logit(probability):
    return math.log(probability / (1 - probability))


def head_log_probabilities(shares):
    """Log probabilities over the fixture head's classes; the classes not given share what is left equally."""
    rest = (1 - sum(shares.values())) / (len(HEAD_CLASSES) - len(shares))
    return {code: math.log(shares.get(code, rest)) for code in HEAD_CLASSES}


def view(*, crop_area=10_000, box=READABLE, background=-9.0, truck_type=None, head=None, **given):
    class_scores = scores(**given)
    answers = {answer: (truck_type or {}).get(answer, -5.0) for answer in TRUCK_ANSWERS}
    class_logits = {code: logit(score) for code, score in class_scores.items()}
    return policy.View(class_scores=class_scores, class_logits=class_logits, background_logit=background,
                       truck_type_logits=answers, crop_area=crop_area, box_width=box[0], box_height=box[1],
                       head_log_probabilities={} if head is None else head_log_probabilities(head))


def observation(stamp, *, left=0.4, top=0.4, width=0.1, height=0.1):
    return (stamp // 1000, stamp, (left, top, left + width, top + height))


class VoteTests(unittest.TestCase):
    def test_the_class_with_the_highest_total_of_view_scores_wins(self):
        decision = policy.decide([view(CAR=0.9), view(VAN=0.5), view(VAN=0.6)])
        self.assertEqual(decision, {'study_class': 'MV', 'capture_class': 'VAN', 'reason': 'highest_total_score'})

    def test_one_confident_view_outweighs_two_weak_ones(self):
        decision = policy.decide([view(BUS=0.9), view(CAR=0.3), view(CAR=0.3)])
        self.assertEqual((decision['study_class'], decision['capture_class']), ('HV', 'BUS'))

    def test_a_track_without_scored_views_is_not_classified(self):
        self.assertEqual(policy.decide([]), {'study_class': 'UNKNOWN', 'capture_class': None, 'reason': 'no_scored_views'})

    def test_capture_classes_tied_inside_one_study_class_still_decide_it(self):
        decision = policy.decide([view(CAR=0.5), view(PICKUP=0.5)])
        self.assertEqual(decision, {'study_class': 'LV', 'capture_class': None, 'reason': 'highest_total_score'})

    def test_capture_classes_tied_across_study_classes_are_not_decided(self):
        decision = policy.decide([view(CAR=0.5), view(VAN=0.5)])
        self.assertEqual(decision, {'study_class': 'UNKNOWN', 'capture_class': None, 'reason': 'tied_study_classes'})

    def test_a_class_the_scheme_leaves_open_keeps_its_capture_class(self):
        decision = policy.decide([view(OTHER=0.8), view(OTHER=0.7)])
        self.assertEqual(decision, {'study_class': 'UNKNOWN', 'capture_class': 'OTHER', 'reason': 'unmapped_vehicle_type'})

    def test_the_larger_half_keeps_the_middle_view_and_the_later_of_equal_views(self):
        self.assertEqual(policy.larger_half([5, 1, 9, 3, 7]), [0, 4, 2])
        self.assertEqual(policy.larger_half([4, 4, 4, 4]), [2, 3])
        self.assertEqual(policy.larger_half([4]), [0])


class NotAVehicleTests(unittest.TestCase):
    def test_a_track_whose_every_view_looks_more_like_background_than_any_class_is_not_classified(self):
        road = dict(CAR=0.004, background=-2.0)
        decision = policy.decide([view(**road), view(**road), view(**road)])
        self.assertEqual(decision, {'study_class': 'UNKNOWN', 'capture_class': None, 'reason': 'background_beats_vehicle'})

    def test_one_view_that_shows_a_vehicle_keeps_the_track(self):
        road = dict(CAR=0.004, background=-2.0)
        decision = policy.decide([view(CAR=0.9), view(**road), view(**road)])
        self.assertEqual(decision, {'study_class': 'LV', 'capture_class': 'CAR', 'reason': 'highest_total_score'})

    def test_a_weakly_scored_vehicle_is_kept_when_background_scores_weaker_still(self):
        faint = dict(CAR=0.004, background=logit(0.004) - 0.5)
        decision = policy.decide([view(**faint), view(**faint), view(**faint)])
        self.assertEqual(decision, {'study_class': 'LV', 'capture_class': 'CAR', 'reason': 'highest_total_score'})

    def test_a_class_level_with_the_best_background_description_is_a_vehicle(self):
        self.assertEqual(policy.decide([view(CAR=0.3, background=logit(0.3))])['study_class'], 'LV')

    def test_distant_views_do_not_hide_a_vehicle_seen_clearly_up_close(self):
        distant, near = dict(CAR=0.004, background=0.0), dict(PICKUP=0.8)
        decision = policy.decide([view(crop_area=area, **seen) for area, seen in
                                  ((900, distant), (1_600, distant), (2_500, distant), (40_000, near), (90_000, near))])
        self.assertEqual(decision, {'study_class': 'LV', 'capture_class': 'PICKUP', 'reason': 'highest_total_score'})

    def test_a_small_view_that_shows_a_vehicle_counts_as_much_as_a_large_one(self):
        vehicle, road = dict(CAR=0.9), dict(CAR=0.004, background=0.0)
        decision = policy.decide([view(crop_area=area, **seen) for area, seen in
                                  ((900, vehicle), (40_000, road), (90_000, road), (60_000, road))])
        self.assertEqual(decision, {'study_class': 'LV', 'capture_class': 'CAR', 'reason': 'highest_total_score'})


class ThreeWheelerTests(unittest.TestCase):
    NAMED = {'study_class': 'UNKNOWN', 'capture_class': THREE_WHEELER, 'reason': 'unmapped_vehicle_type'}

    def test_a_three_wheeler_that_clearly_leads_in_most_views_is_named_and_has_no_study_class(self):
        decision = policy.decide([view(THREE_WHEELER=0.8, MOTORCYCLE=0.05), view(THREE_WHEELER=0.6), view(MOTORCYCLE=0.1, THREE_WHEELER=0.06)])
        self.assertEqual(decision, self.NAMED)

    def test_one_view_of_a_passing_three_wheeler_does_not_name_the_tracked_vehicle(self):
        passing, car = view(THREE_WHEELER=0.9, CAR=0.1), view(CAR=0.05)
        decision = policy.decide([passing, car, car, car, car])
        self.assertEqual(decision, {'study_class': 'LV', 'capture_class': 'CAR', 'reason': 'highest_total_score'})

    def test_the_lead_is_the_median_over_the_views_and_not_the_mean(self):
        passing, motorcycle = view(THREE_WHEELER=0.9), view(MOTORCYCLE=0.02, THREE_WHEELER=0.01)
        self.assertGreater((0.9 - 0.001 + 2 * (0.01 - 0.02)) / 3, policy.CLEAR_LEAD_OF_THREE_WHEELER)
        self.assertEqual(policy.decide([passing, motorcycle, motorcycle])['capture_class'], 'MOTORCYCLE')
        self.assertEqual(policy.decide([passing, passing, motorcycle]), self.NAMED)

    def test_two_views_are_read_by_their_mean_lead(self):
        self.assertEqual(policy.decide([view(THREE_WHEELER=0.5), view(CAR=0.3, THREE_WHEELER=0.1)]), self.NAMED)
        self.assertEqual(policy.decide([view(THREE_WHEELER=0.5), view(CAR=0.6, THREE_WHEELER=0.1)])['capture_class'], 'CAR')

    def test_a_faint_lead_in_every_view_is_not_a_three_wheeler(self):
        faint = dict(THREE_WHEELER=0.012, MOTORCYCLE=0.004)
        decision = policy.decide([view(**faint), view(**faint), view(**faint)])
        self.assertEqual(decision, {'study_class': 'MC', 'capture_class': 'MOTORCYCLE', 'reason': 'highest_total_score'})

    def test_a_lead_exactly_at_the_margin_names_the_three_wheeler(self):
        lead = policy.CLEAR_LEAD_OF_THREE_WHEELER
        self.assertEqual(policy.decide([view(THREE_WHEELER=0.5 + lead, CAR=0.5)]), self.NAMED)
        self.assertEqual(policy.decide([view(THREE_WHEELER=0.5 + lead - 0.001, CAR=0.5)])['capture_class'], 'CAR')

    def test_the_lead_is_over_the_best_other_class_of_each_view(self):
        lead = policy.CLEAR_LEAD_OF_THREE_WHEELER
        ahead_of_car_only = view(THREE_WHEELER=0.5 + lead, CAR=0.5, VAN=0.52)
        self.assertEqual(policy.decide([ahead_of_car_only, ahead_of_car_only])['capture_class'], 'CAR')

    def test_a_clear_three_wheeler_can_still_lose_the_vote(self):
        decision = policy.decide([view(THREE_WHEELER=0.06), view(THREE_WHEELER=0.06), view(BUS=0.95)])
        self.assertEqual(decision, {'study_class': 'HV', 'capture_class': 'BUS', 'reason': 'highest_total_score'})

    def test_without_a_clear_lead_the_three_wheeler_does_not_count_as_a_vehicle_against_background(self):
        scenery = dict(THREE_WHEELER=0.02, background=logit(0.01))
        decision = policy.decide([view(**scenery), view(**scenery)])
        self.assertEqual(decision, {'study_class': 'UNKNOWN', 'capture_class': None, 'reason': 'background_beats_vehicle'})

    def test_a_clear_three_wheeler_is_still_asked_whether_it_is_background(self):
        self.assertEqual(policy.decide([view(THREE_WHEELER=0.5, background=logit(0.4))]), self.NAMED)
        self.assertEqual(policy.decide([view(THREE_WHEELER=0.5, background=logit(0.6))])['reason'], 'background_beats_vehicle')

    def test_a_track_without_a_clear_three_wheeler_is_decided_as_if_the_class_did_not_exist(self):
        generator = random.Random(23)
        for _ in range(500):
            views = [view(background=generator.choice((-9.0, -1.0, 2.0)), box=generator.choice((READABLE, TOO_SMALL)),
                          truck_type={answer: generator.uniform(-6, 6) for answer in TRUCK_ANSWERS},
                          **{code: generator.choice((0.002, 0.05, 0.4, 0.9)) for code in generator.sample(CAPTURE_CODES, 3)})
                     for _ in range(generator.randint(1, 5))]
            if policy.is_clearly_a_three_wheeler(views):
                continue
            without_the_class = [replace(seen, class_scores={**seen.class_scores, THREE_WHEELER: 0.0},
                                         class_logits={**seen.class_logits, THREE_WHEELER: -math.inf}) for seen in views]
            with self.subTest(views=views):
                self.assertEqual(policy.decide(views), policy.decide(without_the_class))

    def test_a_three_wheeler_the_vote_names_is_not_asked_the_truck_type(self):
        cargo = view(THREE_WHEELER=0.7, RIGID_TRUCK_2_AXLE=0.3, truck_type={RIGID: 9.0})
        self.assertEqual(policy.decide([cargo, cargo]), self.NAMED)


class NearTieWithCarTests(unittest.TestCase):
    def test_a_pickup_or_a_van_that_barely_leads_the_car_description_is_a_car(self):
        for lookalike in ('PICKUP', 'VAN'):
            with self.subTest(lookalike=lookalike):
                decision = policy.decide([view(**{lookalike: 0.92, 'CAR': 0.90}), view(**{lookalike: 0.81, 'CAR': 0.80})])
                self.assertEqual(decision, {'study_class': 'LV', 'capture_class': 'CAR', 'reason': 'near_tie_with_car'})

    def test_a_pickup_or_a_van_clearly_ahead_of_the_car_description_keeps_its_class(self):
        self.assertEqual(policy.decide([view(PICKUP=0.9, CAR=0.6), view(PICKUP=0.8, CAR=0.7)]),
                         {'study_class': 'LV', 'capture_class': 'PICKUP', 'reason': 'highest_total_score'})
        self.assertEqual(policy.decide([view(VAN=0.9, CAR=0.6)]),
                         {'study_class': 'MV', 'capture_class': 'VAN', 'reason': 'highest_total_score'})

    def test_the_lead_is_the_mean_over_every_view_of_the_track(self):
        ahead, behind = view(VAN=0.9, CAR=0.8), view(VAN=0.3, CAR=0.36)
        self.assertEqual(policy.decide([ahead, behind, behind])['capture_class'], 'CAR')
        self.assertEqual(policy.decide([ahead, ahead, behind])['capture_class'], 'VAN')

    def test_a_lead_exactly_at_the_margin_keeps_the_class(self):
        lead = policy.CLEAR_LEAD_OVER_CAR
        self.assertEqual(policy.decide([view(VAN=0.5 + lead, CAR=0.5)])['capture_class'], 'VAN')

    def test_other_classes_are_not_measured_against_the_car_description(self):
        for code, study_class in (('MOTORCYCLE', 'MC'), ('MINIBUS', 'MV'), ('BUS', 'HV')):
            with self.subTest(code=code):
                decision = policy.decide([view(**{code: 0.91, 'CAR': 0.90})])
                self.assertEqual(decision, {'study_class': study_class, 'capture_class': code, 'reason': 'highest_total_score'})
        self.assertNotIn(THREE_WHEELER, policy.CAR_LOOKALIKES)

    def test_a_van_the_truck_type_contest_names_is_not_measured_against_the_car_description(self):
        decision = policy.decide([view(RIGID_TRUCK_2_AXLE=0.9, CAR=0.89, VAN=0.88, truck_type={'VAN': 3.0})])
        self.assertEqual(decision, {'study_class': 'MV', 'capture_class': 'VAN', 'reason': 'truck_type_contest'})

    def test_background_is_asked_before_the_near_tie(self):
        decision = policy.decide([view(PICKUP=0.92, CAR=0.90, background=9.0)])
        self.assertEqual(decision['reason'], 'background_beats_vehicle')


class TruckTypeTests(unittest.TestCase):
    def truck(self, answer, *, voted='RIGID_TRUCK_2_AXLE', **changes):
        return view(**{voted: 0.9}, truck_type={answer: 3.0}, **changes)

    def test_a_truck_the_articulated_descriptions_fit_best_is_articulated_whatever_truck_class_the_vote_named(self):
        decision = policy.decide([self.truck(ARTICULATED), self.truck(ARTICULATED), self.truck(RIGID)])
        self.assertEqual(decision, {'study_class': 'HV', 'capture_class': ARTICULATED, 'reason': 'truck_type_contest'})

    def test_a_rigid_truck_never_gets_an_axle_count(self):
        for voted in policy.TRUCK_CLASSES:
            with self.subTest(voted=voted):
                decision = policy.decide([self.truck(RIGID, voted=voted), self.truck(RIGID, voted=voted)])
                self.assertEqual(decision, {'study_class': 'HV', 'capture_class': RIGID, 'reason': 'truck_type_contest'})

    def test_a_van_or_a_bus_the_vote_took_for_a_truck_leaves_the_trucks(self):
        self.assertEqual(policy.decide([self.truck('VAN'), self.truck('VAN')]),
                         {'study_class': 'MV', 'capture_class': 'VAN', 'reason': 'truck_type_contest'})
        self.assertEqual(policy.decide([self.truck('BUS')]),
                         {'study_class': 'HV', 'capture_class': 'BUS', 'reason': 'truck_type_contest'})

    def test_without_a_readable_view_the_truck_type_is_not_named(self):
        decision = policy.decide([self.truck(ARTICULATED, box=TOO_SMALL), self.truck(ARTICULATED, box=(200, 47.9))])
        self.assertEqual(decision, {'study_class': 'HV', 'capture_class': RIGID, 'reason': 'no_readable_truck_view'})

    def test_a_view_exactly_at_the_readable_size_is_read(self):
        side = policy.SUFFICIENT_SHORT_SIDE_PX
        self.assertEqual(policy.decide([self.truck(ARTICULATED, box=(side, side))])['capture_class'], ARTICULATED)

    def test_a_way_out_of_the_trucks_does_not_need_a_readable_view(self):
        decision = policy.decide([self.truck('VAN', box=TOO_SMALL), self.truck('VAN', box=TOO_SMALL)])
        self.assertEqual(decision, {'study_class': 'MV', 'capture_class': 'VAN', 'reason': 'truck_type_contest'})

    def test_views_too_small_to_read_stay_out_when_a_readable_view_exists(self):
        small = [self.truck(RIGID, box=TOO_SMALL) for _ in range(4)]
        self.assertEqual(policy.decide([*small, self.truck(ARTICULATED)])['capture_class'], ARTICULATED)

    def test_the_larger_half_of_the_readable_views_by_box_area_answers(self):
        boxes_and_answers = (((60, 50), RIGID), ((70, 50), RIGID), ((300, 100), ARTICULATED), ((400, 150), ARTICULATED),
                             ((80, 50), RIGID))
        decision = policy.decide([self.truck(answer, box=box) for box, answer in boxes_and_answers])
        self.assertEqual(decision['capture_class'], ARTICULATED)

    def test_answers_are_averaged_over_the_views_that_answer(self):
        strongly_rigid = view(RIGID_TRUCK_2_AXLE=0.9, truck_type={RIGID: 9.0, ARTICULATED: -5.0})
        mildly_articulated = view(RIGID_TRUCK_2_AXLE=0.9, truck_type={ARTICULATED: -4.0, RIGID: -5.0})
        self.assertEqual(policy.decide([mildly_articulated, mildly_articulated, strongly_rigid])['capture_class'], RIGID)

    def test_a_vehicle_the_vote_did_not_call_a_truck_is_not_asked(self):
        decision = policy.decide([view(VAN=0.9, truck_type={ARTICULATED: 9.0}), view(VAN=0.8, truck_type={ARTICULATED: 9.0})])
        self.assertEqual(decision, {'study_class': 'MV', 'capture_class': 'VAN', 'reason': 'highest_total_score'})

    def test_background_is_asked_before_the_truck_type(self):
        decision = policy.decide([self.truck(ARTICULATED, background=9.0)])
        self.assertEqual(decision['reason'], 'background_beats_vehicle')


class ReasonTests(unittest.TestCase):
    def test_every_reason_is_listed_for_the_class_it_can_accompany(self):
        self.assertEqual(policy.REASONS['LV'], frozenset({'highest_total_score', 'near_tie_with_car'}))
        self.assertEqual(policy.REASONS['MC'], frozenset({'highest_total_score'}))
        self.assertEqual(policy.REASONS['MV'], frozenset({'highest_total_score', 'truck_type_contest'}))
        self.assertEqual(policy.REASONS['HV'], frozenset({'highest_total_score', 'truck_type_contest', 'no_readable_truck_view'}))
        self.assertEqual(policy.REASONS['UNKNOWN'], frozenset({
            'no_scored_views', 'background_beats_vehicle', 'tied_study_classes', 'unmapped_vehicle_type'}))
        self.assertEqual(set(policy.REASONS), {*CLASS_ORDER, 'UNKNOWN'})

    def test_every_decision_carries_a_listed_reason_and_a_capture_class_of_its_study_class(self):
        generator = random.Random(11)
        for _ in range(2_000):
            views = [view(crop_area=generator.choice((900, 10_000, 90_000)), box=generator.choice((READABLE, TOO_SMALL)),
                          background=generator.choice((-9.0, -1.0, 2.0)),
                          truck_type={answer: generator.uniform(-6, 6) for answer in TRUCK_ANSWERS},
                          **{generator.choice(CAPTURE_CODES): generator.choice((0.01, 0.3, 0.9))})
                     for _ in range(generator.randint(0, 5))]
            decision = policy.decide(views)
            with self.subTest(decision=decision):
                self.assertIn(decision['reason'], policy.REASONS[decision['study_class']])
                if decision['capture_class'] is not None and decision['study_class'] != 'UNKNOWN':
                    self.assertEqual(policy.class_map()[decision['capture_class']], decision['study_class'])
                self.assertNotIn(decision['capture_class'], ('RIGID_TRUCK_2_AXLE', 'RIGID_TRUCK_3_PLUS_AXLE'))


class ReadViewTests(unittest.TestCase):
    PROMPT_CLASSES = [code for code in CAPTURE_CODES for _ in range(2)]
    FURTHER = [(policy.BACKGROUND, policy.BACKGROUND)] * 3 + [(policy.TRUCK_TYPE, ARTICULATED)] * 2 + [(policy.TRUCK_TYPE, RIGID)] * 2

    def read(self, further_logits, **class_logits):
        prompt_logits = [class_logits.get(code, -8.0) for code in self.PROMPT_CLASSES] + list(further_logits)
        return policy.read_view(prompt_logits, self.PROMPT_CLASSES, self.FURTHER, crop_area=1_200, box_width=40, box_height=30)

    def test_a_view_keeps_its_class_scores_its_class_logits_and_its_sizes(self):
        seen = self.read([-3.0, -1.0, -2.0, 0.0, 0.0, 0.0, 0.0], CAR=2.0, VAN=-1.0)
        self.assertEqual(list(seen.class_scores), CAPTURE_CODES)
        self.assertAlmostEqual(seen.class_scores['CAR'], 1 / (1 + math.exp(-2.0)))
        self.assertEqual(list(seen.class_logits), CAPTURE_CODES)
        self.assertEqual((seen.class_logits['CAR'], seen.class_logits['VAN'], seen.class_logits['BUS']), (2.0, -1.0, -8.0))
        self.assertEqual((seen.crop_area, seen.box_width, seen.box_height), (1_200, 40, 30))

    def test_background_is_its_best_matching_description(self):
        self.assertEqual(self.read([-3.0, -1.0, -2.0, 0.0, 0.0, 0.0, 0.0]).background_logit, -1.0)

    def test_a_truck_type_answer_pools_its_prompts_so_that_the_best_carry_it(self):
        seen = self.read([0.0, 0.0, 0.0, 4.0, -4.0, 1.0, 1.0])
        self.assertEqual(list(seen.truck_type_logits), [ARTICULATED, RIGID])
        self.assertAlmostEqual(seen.truck_type_logits[ARTICULATED], math.log((math.exp(4.0) + math.exp(-4.0)) / 2))
        self.assertAlmostEqual(seen.truck_type_logits[RIGID], 1.0)
        self.assertGreater(seen.truck_type_logits[ARTICULATED], seen.truck_type_logits[RIGID])

    def test_pooling_survives_extreme_logits(self):
        self.assertAlmostEqual(policy.log_mean_exponential([2000.0, 2000.0]), 2000.0)
        self.assertAlmostEqual(policy.log_mean_exponential([-2000.0, 0.0]), -math.log(2))

    def test_rejects_a_row_of_the_wrong_length_or_without_the_further_prompts(self):
        with self.assertRaisesRegex(ValueError, 'one logit'):
            policy.read_view([0.0] * len(self.PROMPT_CLASSES), self.PROMPT_CLASSES, self.FURTHER, crop_area=1, box_width=1, box_height=1)
        with self.assertRaisesRegex(ValueError, 'background logits and truck-type logits'):
            policy.read_view([0.0] * len(self.PROMPT_CLASSES), self.PROMPT_CLASSES, [], crop_area=1, box_width=1, box_height=1)
        with self.assertRaisesRegex(ValueError, 'not finite'):
            self.read([float('nan'), 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])


class ViewChoiceTests(unittest.TestCase):
    def choose(self, observations):
        return policy.choose_views(observations, width=WIDTH, height=HEIGHT)

    def test_a_long_track_gets_views_spread_over_its_whole_life(self):
        chosen = self.choose([observation(stamp) for stamp in range(0, 5_000_000, 33_333)])
        self.assertEqual(len(chosen), policy.MAX_VIEWS_PER_TRACK)
        stamps = [stamp for _, stamp, _ in chosen]
        self.assertEqual(stamps, sorted(stamps))
        self.assertEqual(stamps[0], 0)
        self.assertGreaterEqual(stamps[-1], 3_900_000)
        self.assertTrue(all(later - earlier >= 900_000 for earlier, later in zip(stamps, stamps[1:])))

    def test_a_short_track_gets_one_view_for_every_200_ms_of_its_life(self):
        chosen = self.choose([observation(stamp) for stamp in range(0, 500_000, 33_333)])
        self.assertEqual([stamp for _, stamp, _ in chosen], [0, 199_998, 366_663])

    def test_a_single_observation_is_still_a_view(self):
        only = observation(700_000)
        self.assertEqual(self.choose([only]), [only])

    def test_no_observations_give_no_views(self):
        self.assertEqual(self.choose([]), [])

    def test_a_view_clear_of_the_picture_edge_is_preferred_within_its_part_of_the_track(self):
        clipped = observation(0, left=0.0)
        clear = observation(100_000, left=0.3)
        later = [observation(stamp) for stamp in range(1_000_000, 5_000_000, 100_000)]
        self.assertEqual(self.choose([clipped, clear, *later])[0], clear)

    def test_a_larger_view_is_preferred_only_until_it_shows_enough_detail(self):
        tiny = observation(0, width=0.01, height=0.02)
        readable = observation(100_000, width=0.05, height=0.06)
        huge = observation(200_000, width=0.3, height=0.4)
        later = [observation(stamp) for stamp in range(1_500_000, 7_500_000, 100_000)]
        self.assertEqual(self.choose([tiny, readable, huge, *later])[0], readable)


class CropTests(unittest.TestCase):
    def test_the_crop_adds_a_margin_around_the_box(self):
        self.assertEqual(policy.crop_bounds([100, 200, 300, 400], WIDTH, HEIGHT), (70, 170, 330, 430))

    def test_the_crop_stays_inside_the_picture(self):
        self.assertEqual(policy.crop_bounds([0, 5, 1910.5, 1080], WIDTH, HEIGHT), (0, 0, 1920, 1080))


class TrainedHeadTests(unittest.TestCase):
    def setUp(self):
        self.fixture = {'classes': HEAD_CLASSES, 'answers': HEAD_ANSWERS, 'zero_shot_weight': 1.0}
        patcher = patch.object(policy, 'head', return_value=self.fixture)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_head_names_the_class_when_the_zero_shot_scores_barely_tell_two_classes_apart(self):
        decision = policy.decide_with_head([view(PICKUP=0.6, CAR=0.5, head={'CAR': 0.9, 'PICKUP': 0.05})] * 3)
        self.assertEqual(policy.decide([view(PICKUP=0.6, CAR=0.5)] * 3)['capture_class'], 'PICKUP')
        self.assertEqual(decision, {'study_class': 'LV', 'capture_class': 'CAR', 'reason': 'trained_head_with_zero_shot_scores'})

    def test_a_clear_zero_shot_answer_outweighs_a_hesitant_head(self):
        decision = policy.decide_with_head([view(VAN=0.9, CAR=0.01, head={'CAR': 0.5, 'VAN': 0.4})] * 3)
        self.assertEqual((decision['study_class'], decision['capture_class']), ('MV', 'VAN'))

    def test_the_head_alone_decides_when_the_zero_shot_share_has_no_weight(self):
        self.fixture['zero_shot_weight'] = 0.0
        decision = policy.decide_with_head([view(VAN=0.9, CAR=0.01, head={'CAR': 0.5, 'VAN': 0.4})] * 3)
        self.assertEqual(decision['capture_class'], 'CAR')

    def test_both_scores_are_averaged_over_the_views(self):
        sure, unsure = {'BUS': 0.98, 'CAR': 0.01}, {'CAR': 0.55, 'BUS': 0.4}
        decision = policy.decide_with_head([view(CAR=0.5, BUS=0.5, head=sure), view(CAR=0.5, BUS=0.5, head=unsure),
                                            view(CAR=0.5, BUS=0.5, head=unsure)])
        self.assertEqual((decision['study_class'], decision['capture_class']), ('HV', 'BUS'))

    def test_a_track_that_shows_no_vehicle_stays_without_a_class_whatever_the_head_says(self):
        road = dict(CAR=0.004, background=-2.0, head={'CAR': 0.99})
        decision = policy.decide_with_head([view(**road), view(**road)])
        self.assertEqual(decision, {'study_class': 'UNKNOWN', 'capture_class': None, 'reason': 'background_beats_vehicle'})

    def test_a_three_wheeler_stays_the_decision_of_the_zero_shot_rule(self):
        tuk_tuk = dict(THREE_WHEELER=0.6, MOTORCYCLE=0.2, head={'CAR': 0.99})
        decision = policy.decide_with_head([view(**tuk_tuk), view(**tuk_tuk), view(**tuk_tuk)])
        self.assertEqual(decision, {'study_class': 'UNKNOWN', 'capture_class': THREE_WHEELER, 'reason': 'unmapped_vehicle_type'})

    def test_the_head_never_answers_no_vehicle_or_three_wheeler(self):
        for refused in (zero_shot_head.NOT_A_VEHICLE, THREE_WHEELER):
            decision = policy.decide_with_head([view(CAR=0.6, head={refused: 0.9, 'VAN': 0.06})] * 2)
            self.assertIn(decision['capture_class'], HEAD_ANSWERS, refused)
            self.assertNotEqual(decision['study_class'], 'UNKNOWN', refused)

    def test_an_answer_the_scheme_leaves_open_keeps_its_capture_class(self):
        decision = policy.decide_with_head([view(CAR=0.6, OTHER=0.6, head={'OTHER': 0.95})] * 2)
        self.assertEqual(decision, {'study_class': 'UNKNOWN', 'capture_class': 'OTHER', 'reason': 'unmapped_vehicle_type'})

    def test_a_track_without_views_is_not_classified(self):
        self.assertEqual(policy.decide_with_head([])['reason'], 'no_scored_views')

    def test_views_scored_without_the_head_are_refused(self):
        with self.assertRaisesRegex(ValueError, 'not scored with the trained head'):
            policy.decide_with_head([view(CAR=0.9), view(CAR=0.9)])

    def test_class_log_shares_sum_to_one_and_keep_the_order_of_the_logits(self):
        shares = policy.class_log_shares(view(CAR=0.9, VAN=0.3))
        self.assertAlmostEqual(sum(math.exp(share) for share in shares.values()), 1.0)
        self.assertGreater(shares['CAR'], shares['VAN'])
        self.assertGreater(shares['VAN'], shares['BUS'])

    def test_every_reason_the_rule_gives_is_listed_for_its_study_class(self):
        self.assertEqual(policy.HEAD_REASONS['LV'], policy.REASONS['LV'] | {'trained_head_with_zero_shot_scores'})
        self.assertEqual(policy.HEAD_REASONS['UNKNOWN'], policy.REASONS['UNKNOWN'])
        self.assertEqual(set(policy.HEAD_REASONS), set(policy.REASONS))


class ReadViewTests(unittest.TestCase):
    PROMPT_CLASSES = [code for code in CAPTURE_CODES for _ in range(2)]
    FURTHER = [(policy.BACKGROUND, policy.BACKGROUND), *((policy.TRUCK_TYPE, answer) for answer in TRUCK_ANSWERS)]

    def row(self, head_values=()):
        return [-4.0] * len(self.PROMPT_CLASSES) + [-6.0] * len(self.FURTHER) + list(head_values)

    def read(self, row, **keywords):
        return policy.read_view(row, self.PROMPT_CLASSES, self.FURTHER, crop_area=100, box_width=10, box_height=10, **keywords)

    def test_a_row_without_a_head_gives_a_view_without_head_log_probabilities(self):
        self.assertEqual(self.read(self.row()).head_log_probabilities, {})

    def test_the_end_of_the_row_is_read_as_the_log_probability_of_each_head_class(self):
        read = self.read(self.row([-0.1, -3.0]), head_classes=['CAR', 'VAN'])
        self.assertEqual(read.head_log_probabilities, {'CAR': -0.1, 'VAN': -3.0})
        self.assertEqual(read.background_logit, -6.0)
        self.assertEqual(set(read.truck_type_logits), set(TRUCK_ANSWERS))

    def test_rejects_a_row_of_the_wrong_length_and_a_log_probability_that_is_not_finite(self):
        with self.assertRaisesRegex(ValueError, 'every head class'):
            self.read(self.row([-0.1]), head_classes=['CAR', 'VAN'])
        with self.assertRaisesRegex(ValueError, 'every head class'):
            self.read(self.row([-0.1, -3.0]))
        with self.assertRaisesRegex(ValueError, 'not finite'):
            self.read(self.row([-0.1, float('-inf')]), head_classes=['CAR', 'VAN'])


class PolicyDescriptionTests(unittest.TestCase):
    def test_the_description_records_every_setting_that_changes_a_decision(self):
        description = policy.policy()
        self.assertEqual(description['policy_id'], 'zero_shot_track_v4')
        self.assertEqual(description['max_views_per_track'], 5)
        self.assertNotIn('vehicle_score_floor', description)
        self.assertEqual(description['not_a_vehicle_views'], 'every_view')
        self.assertEqual(description['near_tie_with_car_classes'], ['PICKUP', 'VAN'])
        self.assertEqual(description['near_tie_with_car_lead'], 0.03)
        self.assertEqual(description['near_tie_with_car_statistic'], 'mean_over_views_of_class_score_minus_car_score')
        self.assertEqual(description['three_wheeler_class'], THREE_WHEELER)
        self.assertEqual(description['three_wheeler_lead'], 0.03)
        self.assertEqual(description['three_wheeler_statistic'], 'median_over_views_of_class_score_minus_best_other_class_score')
        self.assertEqual(description['three_wheeler_without_lead'], 'class_takes_no_part_in_the_background_question_or_the_vote')
        self.assertEqual(description['truck_type_classes'], list(policy.TRUCK_CLASSES))
        self.assertEqual(description['truck_type_answers'], list(TRUCK_ANSWERS))
        self.assertEqual(description['truck_type_readable_short_side_px'], 48)
        self.assertEqual(description['truck_type_rigid_class'], RIGID)
        self.assertEqual(description['truck_type_unreadable_class'], RIGID)
        self.assertEqual(description['class_map']['VAN'], 'MV')
        self.assertIsNone(description['class_map']['OTHER'])
        self.assertIsNone(description['class_map'][THREE_WHEELER])
        self.assertRegex(description['prompts_sha256'], r'^[0-9a-f]{64}$')
        self.assertRegex(description['contests_sha256'], r'^[0-9a-f]{64}$')
        self.assertEqual(description['contests_version'], 'zero-shot-contests-v1-draft')

    def test_the_scorer_is_given_the_background_and_every_truck_type_answer(self):
        further = policy.further_prompts()
        self.assertEqual(list(further), [(policy.BACKGROUND, policy.BACKGROUND), *((policy.TRUCK_TYPE, answer) for answer in TRUCK_ANSWERS)])
        self.assertTrue(all(len(texts) >= 6 for texts in further.values()))

    def test_the_shipped_head_answers_with_capture_classes_and_never_with_no_vehicle_or_three_wheeler(self):
        head = policy.head()
        self.assertLessEqual(set(head['classes']), {*CAPTURE_CODES, zero_shot_head.NOT_A_VEHICLE})
        self.assertEqual(head['answers'], [code for code in head['classes']
                                           if code not in (zero_shot_head.NOT_A_VEHICLE, THREE_WHEELER)])
        self.assertLessEqual({'CAR', 'PICKUP', 'VAN', 'BUS', 'MOTORCYCLE', ARTICULATED}, set(head['answers']))

    def test_the_head_rule_describes_the_zero_shot_rule_and_pins_the_head(self):
        description, head = policy.head_policy(), policy.head()
        self.assertEqual(description['policy_id'], 'zero_shot_head_track_v5')
        self.assertEqual({key: value for key, value in description.items() if key in policy.policy() and key != 'policy_id'},
                         {key: value for key, value in policy.policy().items() if key != 'policy_id'})
        self.assertEqual(description['head_sha256'], head['sha256'])
        self.assertEqual(description['head_weights_sha256'], head['weights_sha256'])
        self.assertRegex(description['head_weights_sha256'], r'^[0-9a-f]{64}$')
        self.assertEqual(description['head_classes'], head['classes'])
        self.assertEqual(description['head_answers'], head['answers'])
        self.assertEqual(description['head_zero_shot_weight'], head['zero_shot_weight'])

    def test_each_rule_is_found_by_its_policy_id(self):
        self.assertEqual(set(policy.RULES), {'zero_shot_track_v4', 'zero_shot_head_track_v5'})
        zero_shot, with_head = policy.RULES['zero_shot_track_v4'], policy.RULES['zero_shot_head_track_v5']
        self.assertEqual((zero_shot.decide, zero_shot.reasons, zero_shot.policy()), (policy.decide, policy.REASONS, policy.policy()))
        self.assertIsNone(zero_shot.head())
        self.assertEqual((with_head.decide, with_head.reasons, with_head.policy()),
                         (policy.decide_with_head, policy.HEAD_REASONS, policy.head_policy()))
        self.assertEqual(with_head.head(), policy.head())

    def test_every_mapped_class_is_a_study_class(self):
        self.assertLessEqual({code for code in policy.class_map().values() if code is not None}, set(CLASS_ORDER))
        self.assertEqual(set(policy.class_map()), set(CAPTURE_CODES))


if __name__ == '__main__':
    unittest.main()
