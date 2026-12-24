"""Tests for the view choice and the track decision of the zero-shot recording classifier."""
import unittest

from dataset_tools.capture_classes import load_capture_taxonomy
from study_classification import CLASS_ORDER, zero_shot_policy as policy

WIDTH, HEIGHT = 1920, 1080
CAPTURE_CODES = [item['code'] for item in load_capture_taxonomy()['classes']]


def scores(**given):
    return {code: given.get(code, 0.001) for code in CAPTURE_CODES}


def observation(stamp, *, left=0.4, top=0.4, width=0.1, height=0.1):
    return (stamp // 1000, stamp, (left, top, left + width, top + height))


def decide(view_scores, view_areas=None):
    return policy.decide(view_scores, view_areas or [10_000] * len(view_scores))


class DecisionTests(unittest.TestCase):
    def test_the_class_with_the_highest_total_of_view_scores_wins(self):
        decision = decide([scores(CAR=0.9), scores(VAN=0.5), scores(VAN=0.6)])
        self.assertEqual(decision, {'study_class': 'MV', 'capture_class': 'VAN', 'reason': 'highest_total_score'})

    def test_one_confident_view_outweighs_two_weak_ones(self):
        decision = decide([scores(BUS=0.9), scores(CAR=0.3), scores(CAR=0.3)])
        self.assertEqual((decision['study_class'], decision['capture_class']), ('HV', 'BUS'))

    def test_a_track_whose_typical_view_matches_no_class_is_not_classified(self):
        decision = decide([scores(CAR=0.9), scores(CAR=0.004), scores(BUS=0.003)])
        self.assertEqual(decision, {'study_class': 'UNKNOWN', 'capture_class': None,
                                    'reason': 'typical_view_below_vehicle_floor'})

    def test_a_typical_view_exactly_on_the_floor_is_a_vehicle(self):
        floor = policy.VEHICLE_SCORE_FLOOR
        self.assertEqual(decide([scores(CAR=floor)])['study_class'], 'LV')

    def test_distant_views_do_not_hide_a_vehicle_seen_clearly_up_close(self):
        distant, near = scores(CAR=0.004), scores(PICKUP=0.8)
        decision = decide([distant, distant, distant, near, near], [900, 1_600, 2_500, 40_000, 90_000])
        self.assertEqual(decision, {'study_class': 'LV', 'capture_class': 'PICKUP', 'reason': 'highest_total_score'})

    def test_the_larger_views_decide_whether_there_is_a_vehicle_wherever_they_fall_in_the_track(self):
        decision = decide([scores(CAR=0.9), scores(CAR=0.004), scores(CAR=0.9), scores(CAR=0.003), scores(CAR=0.002)],
                          [900, 40_000, 1_600, 90_000, 60_000])
        self.assertEqual(decision['reason'], 'typical_view_below_vehicle_floor')

    def test_the_larger_half_keeps_the_middle_view_and_the_later_of_equal_views(self):
        self.assertEqual(policy.larger_half([5, 1, 9, 3, 7]), [0, 4, 2])
        self.assertEqual(policy.larger_half([4, 4, 4, 4]), [2, 3])
        self.assertEqual(policy.larger_half([4]), [0])

    def test_every_view_needs_its_crop_area(self):
        with self.assertRaisesRegex(ValueError, 'crop area'):
            policy.decide([scores(CAR=0.9), scores(CAR=0.9)], [10_000])

    def test_a_track_without_scored_views_is_not_classified(self):
        self.assertEqual(decide([]), {'study_class': 'UNKNOWN', 'capture_class': None, 'reason': 'no_scored_views'})

    def test_capture_classes_tied_inside_one_study_class_still_decide_it(self):
        decision = decide([scores(CAR=0.5), scores(PICKUP=0.5)])
        self.assertEqual(decision, {'study_class': 'LV', 'capture_class': None, 'reason': 'highest_total_score'})

    def test_capture_classes_tied_across_study_classes_are_not_decided(self):
        decision = decide([scores(CAR=0.5), scores(VAN=0.5)])
        self.assertEqual(decision, {'study_class': 'UNKNOWN', 'capture_class': None, 'reason': 'tied_study_classes'})

    def test_a_class_the_scheme_leaves_open_keeps_its_capture_class(self):
        decision = decide([scores(OTHER=0.8), scores(OTHER=0.7)])
        self.assertEqual(decision, {'study_class': 'UNKNOWN', 'capture_class': 'OTHER', 'reason': 'unmapped_vehicle_type'})

    def test_every_reason_is_listed_for_the_class_it_can_accompany(self):
        for study_class in CLASS_ORDER:
            self.assertEqual(policy.REASONS[study_class], frozenset({'highest_total_score'}))
        self.assertEqual(policy.REASONS['UNKNOWN'], frozenset({
            'no_scored_views', 'typical_view_below_vehicle_floor', 'tied_study_classes', 'unmapped_vehicle_type'}))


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


class PolicyDescriptionTests(unittest.TestCase):
    def test_the_description_records_every_setting_that_changes_a_decision(self):
        description = policy.policy()
        self.assertEqual(description['policy_id'], 'zero_shot_track_v1')
        self.assertEqual(description['max_views_per_track'], 5)
        self.assertEqual(description['vehicle_score_floor'], 0.02)
        self.assertEqual(description['vehicle_floor_views'], 'larger_half_by_crop_area')
        self.assertEqual(description['class_map']['VAN'], 'MV')
        self.assertIsNone(description['class_map']['OTHER'])
        self.assertRegex(description['prompts_sha256'], r'^[0-9a-f]{64}$')

    def test_every_mapped_class_is_a_study_class(self):
        self.assertLessEqual({code for code in policy.class_map().values() if code is not None}, set(CLASS_ORDER))
        self.assertEqual(set(policy.class_map()), set(CAPTURE_CODES))


if __name__ == '__main__':
    unittest.main()
