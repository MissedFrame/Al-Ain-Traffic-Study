import unittest

from study_classification.specialist_visual_pilot import decide_track
from study_classification.visual_pilot import SUBTYPE_CLASSES


def view_scores(*, lv=.16, mv=.20, **prompts):
    weights = dict.fromkeys(SUBTYPE_CLASSES, 1.) | prompts
    total = sum(weights.values())
    return {"body_cosines": {"LV": lv, "MV": mv},
            "original_prompt_scores": {key: value / total for key, value in weights.items()}}


def views(*scores, height=70):
    return [{"pts": index * 12_000, "width_px": 100, "height_px": height, "scores": row}
            for index, row in enumerate(scores)]


def observations(*labels, confidence=.80):
    return {"observations": [{"elapsed_us": index * 250_000, "label": label, "confidence": confidence}
                             for index, label in enumerate(labels)]}


MV_VIEW = view_scores(van=2.2, small_delivery_vehicle=2.2, passenger_car=1.6, ambiguous_pickup=2.4)
MC_VIEW = view_scores(motorcycle=2., ambiguous_pickup=3.)
LV_VIEW = view_scores(passenger_car=30.)
UNKNOWN_VIEW = view_scores(ambiguous_pickup=50.)


class VehicleBodyPilotTests(unittest.TestCase):
    def test_body_prototypes_agree_on_mv_despite_generic_car_label(self):
        result = decide_track(views(*[MV_VIEW] * 3), observations("car", "car", "car"))
        self.assertEqual(result, ("MV", "consistent_enclosed_van_body"))

    def test_generic_car_alone_cannot_assign_a_study_class(self):
        self.assertEqual(decide_track(views(*[UNKNOWN_VIEW] * 3), observations("car", "car", "car")),
                         (None, "ambiguous_or_out_of_scope"))

    def test_requires_three_different_valid_views(self):
        self.assertEqual(decide_track(views(MV_VIEW, MV_VIEW), {}), (None, "insufficient_views"))
        repeated = [dict(row, pts=0) for row in views(*[MV_VIEW] * 3)]
        with self.assertRaises(ValueError):
            decide_track(repeated, {})

    def test_rejects_low_profile_vehicle_or_competing_body_evidence(self):
        self.assertIsNone(decide_track(views(*[MV_VIEW] * 3, height=35), {})[0])
        looks_like_car = view_scores(lv=.22, mv=.20, van=2.2, small_delivery_vehicle=2.2,
                                     passenger_car=1.6, ambiguous_pickup=2.4)
        self.assertIsNone(decide_track(views(MV_VIEW, MV_VIEW, looks_like_car), {})[0])
        self.assertIsNone(decide_track(views(MV_VIEW, MV_VIEW, UNKNOWN_VIEW), {})[0])

    def test_mc_needs_confident_temporal_and_visual_evidence(self):
        self.assertEqual(decide_track(views(*[MC_VIEW] * 3), observations(*["motorcycle"] * 3)),
                         ("MC", "persistent_motorcycle_with_visual_support"))
        self.assertEqual(decide_track(views(*[MC_VIEW] * 3), observations(*["motorcycle"] * 3, confidence=.49)),
                         (None, "ambiguous_or_out_of_scope"))
        self.assertEqual(decide_track(views(*[MC_VIEW] * 3), observations("motorcycle", "motorcycle", "bicycle")),
                         (None, "ambiguous_or_out_of_scope"))
        self.assertIsNone(decide_track(views(*[UNKNOWN_VIEW] * 3), observations(*["motorcycle"] * 3))[0])

    def test_retains_strong_baseline_decision(self):
        self.assertEqual(decide_track(views(*[LV_VIEW] * 3), observations(*["car"] * 3)),
                         ("LV", "consistent_subtype"))

    def test_classification_is_invariant_to_order_and_extra_metadata(self):
        result = decide_track(views(*[MV_VIEW] * 3), {})
        expected = views(*[MV_VIEW] * 3)
        expected[0].update(track_id="arbitrary", reference_class="HV")
        self.assertEqual(decide_track(expected[::-1], {"source_track_id": 73}), result)

    def test_rejects_nonfinite_score(self):
        with self.assertRaises(ValueError):
            decide_track(views(view_scores(mv=float("nan")), MV_VIEW, MV_VIEW), {})


if __name__ == "__main__":
    unittest.main()
