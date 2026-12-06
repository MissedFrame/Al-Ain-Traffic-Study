import unittest

from study_classification.automatic_vehicle_crops import select_and_classify
from study_classification.visual_pilot import SUBTYPE_CLASSES


def crop(index, *, height=70, overlap=0.0, boundary=False, **prompts):
    weights = dict.fromkeys(SUBTYPE_CLASSES, 1.0) | prompts
    total = sum(weights.values())
    return {
        "pts": index * 6_000, "elapsed_us": index * 200_000,
        "width_px": 100, "height_px": height,
        "box": [0.3, 0.4, 0.35, 0.47],
        "boundary": boundary, "overlap_fraction": overlap,
        "crop_pixels_sha256": f"{index:064x}",
        "scores": {"body_cosines": {"LV": 0.16, "MV": 0.20},
                   "original_prompt_scores": {key: value / total for key, value in weights.items()}},
    }


def van_crop(index, **kwargs):
    return crop(index, van=2.2, small_delivery_vehicle=2.2, passenger_car=1.6, ambiguous_pickup=2.4, **kwargs)


class AutomaticVehicleCropTests(unittest.TestCase):
    def test_repeated_tall_body_views_can_recover_mv(self):
        views = [van_crop(index) for index in range(6)]
        outcome = select_and_classify(views, [])
        self.assertEqual(outcome["class"], "MV")
        self.assertEqual(outcome["selected_pts"], [0, 12_000, 30_000])

    def test_cannot_select_a_few_flattering_frames_from_a_conflicted_sequence(self):
        views = [van_crop(index) if index % 2 == 0 else crop(index, ambiguous_pickup=50)
                 for index in range(8)]
        self.assertEqual(select_and_classify(views, [])["class"], "UNKNOWN")

    def test_low_profile_view_episode_does_not_force_mv(self):
        views = [van_crop(index, height=65) for index in range(7)]
        self.assertEqual(select_and_classify(views, [])["class"], "UNKNOWN")

    def test_border_overlap_and_pixel_duplicates_do_not_create_support(self):
        a, b, c, duplicate, clipped, occluded = [van_crop(index) for index in range(6)]
        duplicate["crop_pixels_sha256"] = a["crop_pixels_sha256"]
        clipped["boundary"] = True
        occluded["overlap_fraction"] = .40
        result = select_and_classify([a, b, c, duplicate, clipped, occluded], [])
        self.assertEqual((result["class"], result["usable_views"]), ("UNKNOWN", 3))

    def test_cannot_combine_votes_across_a_gap_or_an_abrupt_box_jump(self):
        self.assertEqual(select_and_classify([van_crop(i) for i in (0, 1, 2, 7, 8, 9)], [])["class"], "UNKNOWN")
        views = [van_crop(index) for index in range(6)]
        for view in views[3:]:
            view["box"] = [0.55, 0.4, 0.6, 0.47]
        self.assertEqual(select_and_classify(views, [])["class"], "UNKNOWN")

    def test_motorcycle_corroborates_observed_rider_overlap(self):
        views = [crop(index, overlap=.35, motorcycle=2.0, ambiguous_pickup=3.0) for index in range(4)]
        observations = [{"elapsed_us": item["elapsed_us"], "label": "motorcycle", "confidence": .7} for item in views]
        self.assertEqual(select_and_classify(views, observations)["class"], "MC")
        self.assertEqual(select_and_classify(views, [])["class"], "UNKNOWN")

    def test_conflicting_strong_tracks_abstain(self):
        views = [van_crop(i) for i in range(6)] + [crop(i, passenger_car=30) for i in (10, 12, 14)]
        outcome = select_and_classify(views, [])
        self.assertEqual((outcome["class"], outcome["reason"]), ("UNKNOWN", "conflicting_coherent_views"))

    def test_body_class_cannot_ignore_contradictory_views_in_the_same_segment(self):
        views = [crop(i, passenger_car=30) if i in (0, 4, 8) else crop(i, heavy_truck=30)
                 for i in range(9)]
        self.assertEqual(select_and_classify(views, [])["class"], "UNKNOWN")

    def test_mv_abstains_when_a_later_window_strongly_supports_lv(self):
        views = [van_crop(i) for i in range(6)] + [crop(i, passenger_car=30) for i in range(6, 12)]
        outcome = select_and_classify(views, [])
        self.assertEqual((outcome["class"], outcome["reason"]), ("UNKNOWN", "conflicting_coherent_views"))

    def test_mc_visual_votes_cannot_use_detector_support_after_a_gap(self):
        early = [crop(i, motorcycle=2.0, ambiguous_pickup=3.0) for i in range(5)]
        late = [crop(i, passenger_car=30) for i in range(50, 55)]
        good = {"label": "motorcycle", "confidence": .7}
        observations = [{"elapsed_us": view["elapsed_us"], "label": "car", "confidence": .7} for view in early]
        observations += [{"elapsed_us": i * 25_000, **good} for i in range(400, 433)]
        self.assertNotEqual(select_and_classify(early + late, observations)["class"], "MC")

    def test_ignored_vehicle_metadata_and_order_do_not_affect_selection(self):
        views = [van_crop(i) for i in range(6)]
        renamed = [dict(view, source_track_id=99, reference_class="HV") for view in reversed(views)]
        self.assertEqual(select_and_classify(views, []), select_and_classify(renamed, []))

    def test_rejects_duplicate_time_and_excess_candidate_budget(self):
        with self.assertRaises(ValueError):
            select_and_classify([van_crop(0), van_crop(0)], [])
        with self.assertRaises(ValueError):
            select_and_classify([van_crop(i) for i in range(97)], [])


if __name__ == "__main__":
    unittest.main()
