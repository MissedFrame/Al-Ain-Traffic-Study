import unittest

from study_classification.uvh26_matching import TrackMatch, classify_track, match_frame


class FrameAssociationTests(unittest.TestCase):
    box = (0.20, 0.20, 0.40, 0.40)

    def test_maps_supported_uvh_labels_and_retains_abstentions(self):
        labels = {
            "Sedan": "LV", "Hatchback": "LV", "SUV": "LV", "Van": "MV",
            "LCV": "MV", "Mini-bus": "MV", "Tempo-traveller": "MV", "Truck": "HV",
            "Bus": "HV", "Two-wheeler": "MC", "MUV": None, "Pickup": None,
            "Bicycle": None, "Three-wheeler": None, "Others": None,
        }
        for label, expected in labels.items():
            with self.subTest(label=label):
                [match] = match_frame({5: self.box}, [(label, 0.9, self.box)]).values()
                self.assertEqual(match, TrackMatch(label, expected, 0.9, 1.0))

    def test_filters_low_detection_confidence_and_rejects_invalid_input(self):
        self.assertEqual(match_frame({5: self.box}, [("Sedan", 0.34, self.box)]), {})
        with self.assertRaisesRegex(ValueError, "detection score"):
            match_frame({}, [("Sedan", float("nan"), self.box)])
        with self.assertRaisesRegex(ValueError, "nonempty normalized xyxy box"):
            match_frame({5: (0.2, 0.2, 0.2, 0.4)}, [])
        with self.assertRaisesRegex(ValueError, "positive saved track ID"):
            match_frame({0: self.box}, [])

    def test_requires_mutually_decisive_match_with_overlapping_tracks(self):
        detection = [("Sedan", 0.9, self.box)]
        nearly_identical = (0.21, 0.20, 0.41, 0.40)
        farther = (0.24, 0.20, 0.44, 0.40)
        self.assertEqual(match_frame({8: nearly_identical, 5: self.box}, detection), {})
        self.assertEqual(list(match_frame({8: farther, 5: self.box}, detection)), [5])

    def test_unmapped_prediction_can_make_a_track_ambiguous(self):
        detections = [("Sedan", 0.99, self.box), ("MUV", 0.93, self.box)]
        self.assertEqual(match_frame({5: self.box}, detections), {})
        self.assertEqual(match_frame({5: self.box}, reversed(detections)), {})

    def test_disjoint_associations_preserve_track_ids_and_detection_order(self):
        other = (0.45, 0.40, 0.70, 0.65)
        tracks = {22: other, 7: self.box}
        detections = [("Bus", 0.85, other), ("Hatchback", 0.87, self.box)]
        matches = match_frame(tracks, detections)
        self.assertEqual({track_id: match.study_class for track_id, match in matches.items()}, {7: "LV", 22: "HV"})
        self.assertEqual(matches, match_frame(tracks, reversed(detections)))

    def test_touching_boxes_do_not_compete_or_change_detection_indices(self):
        tracks = {3: self.box}
        detections = [
            ("Two-wheeler", 0.99, (0.4, 0.2, 0.6, 0.4)),
            ("Bus", 0.9, (0.2, 0.4, 0.4, 0.6)),
            ("Sedan", 0.8, self.box),
        ]
        indices = {}
        self.assertEqual(match_frame(tracks, detections, matched_indices=indices)[3].study_class, "LV")
        self.assertEqual(indices, {3: 2})

    def test_two_wheeler_can_extend_upward_to_contain_rider(self):
        track = (0.40, 0.55, 0.50, 0.65)
        bike_with_rider = (0.39, 0.35, 0.51, 0.65)
        [match] = match_frame({5: track}, [("Two-wheeler", 0.9, bike_with_rider)]).values()
        self.assertEqual(match.study_class, "MC")
        self.assertTrue(match.rider_containment)
        self.assertLess(match.overlap, 0.35)
        self.assertEqual(match_frame({5: track}, [("Sedan", 0.9, bike_with_rider)]), {})
        wide_box = (0.28, 0.49, 0.60, 0.65)
        self.assertEqual(match_frame({5: track}, [("Two-wheeler", 0.9, wide_box)]), {})


class TrackVotingTests(unittest.TestCase):
    sedan = TrackMatch("Sedan", "LV", 0.92, 0.85)
    hatchback = TrackMatch("Hatchback", "LV", 0.93, 0.76)
    suv = TrackMatch("SUV", "LV", 0.87, 0.88)
    truck = TrackMatch("Truck", "HV", 0.97, 0.76)
    muv = TrackMatch("MUV", None, 0.98, 0.88)

    def test_lumps_related_raw_labels_and_adds_evidence_only_once(self):
        observations = [(500_000, self.suv), (0, self.sedan), (10_000, self.truck), (250_000, self.hatchback)]
        result = classify_track(observations)
        self.assertEqual(result, {
            "study_class": "LV", "reason": "consistent_track_votes", "matched_views": 4,
            "independent_views": 3, "mapped_views": 3, "supporting_views": 3,
            "support_span_us": 500_000, "votes": {"LV": 3},
            "raw_labels": {"Hatchback": 1, "SUV": 1, "Sedan": 1},
        })
        self.assertEqual(classify_track(reversed(observations)), result)

    def test_denominator_includes_unmapped_views(self):
        observations = [(0, self.sedan), (250_000, self.sedan), (500_000, self.sedan)]
        self.assertEqual(classify_track(observations + [(750_000, self.muv)])["study_class"], "LV")
        result = classify_track(observations + [(750_000, self.muv), (1_000_000, self.muv)])
        self.assertEqual(result["study_class"], "UNKNOWN")
        self.assertEqual(result["reason"], "insufficient_agreeing_views")
        self.assertEqual(result["raw_labels"], {"MUV": 2, "Sedan": 3})

    def test_conflicting_labels_stay_unknown(self):
        observations = [(0, self.sedan), (250_000, self.truck), (500_000, self.sedan), (750_000, self.truck)]
        result = classify_track(observations)
        self.assertEqual(result["study_class"], "UNKNOWN")
        self.assertEqual(result["reason"], "conflicting_study_classes")
        self.assertEqual(result["votes"], {"HV": 2, "LV": 2})

    def test_unknown_outcomes_explain_missing_unmapped_and_short_evidence(self):
        cases = (
            ([], "no_matched_views"),
            ([(0, self.muv)], "unmapped_vehicle_type"),
            ([(0, self.sedan), (10_000, self.sedan), (500_000, self.sedan)], "insufficient_independent_views"),
            ([(0, self.sedan), (200_000, self.sedan), (400_000, self.sedan)], "insufficient_support_span"),
        )
        for observations, reason in cases:
            with self.subTest(reason=reason):
                result = classify_track(observations)
                self.assertEqual(result["study_class"], "UNKNOWN")
                self.assertEqual(result["reason"], reason)

    def test_rejects_duplicate_timestamps_and_inconsistent_mappings(self):
        with self.assertRaisesRegex(ValueError, "unique nonnegative"):
            classify_track([(0, self.sedan), (0, self.truck)])
        with self.assertRaisesRegex(ValueError, "valid track association"):
            classify_track([(0, TrackMatch("Sedan", "HV", 0.9, 0.75))])

    def test_only_valid_frame_associations_can_vote(self):
        for view in (
            TrackMatch("Sedan", "LV", 0.3, 0.8),
            TrackMatch("Sedan", "LV", 0.8, 0.3),
            TrackMatch("Sedan", "LV", 0.8, 0.3, True),
        ):
            with self.subTest(view=view), self.assertRaisesRegex(ValueError, "valid .*association"):
                classify_track([(0, view)])
        rider = TrackMatch("Two-wheeler", "MC", 0.9, 0.28, True)
        result = classify_track([(0, rider), (250_000, rider), (500_000, rider)])
        self.assertEqual(result["study_class"], "MC")


if __name__ == "__main__":
    unittest.main()
