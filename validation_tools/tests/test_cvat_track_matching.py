import unittest

from validation_tools.cvat_track_matching import match_references, observed_identity_switches


LEFT = [0.10, 0.10, 0.30, 0.30]
RIGHT = [0.60, 0.10, 0.80, 0.30]


def reference(*pts, box=LEFT):
    return {"anchors": [{"pts": point, "source_frame": index, "reference_box": box}
                        for index, point in enumerate(pts)]}


def observed(track=1, box=LEFT, label="car", confirmed=False, visible=True):
    return track, label, box, confirmed, visible


class CvatTrackMatchingTests(unittest.TestCase):
    def test_confirmed_lifecycle_includes_earlier_observed_hits(self):
        rows = match_references({"V1": reference(10, 12)},
                                {10: [observed()], 12: [observed(confirmed=True)]}, {1})
        self.assertEqual(rows["V1"]["source_track_id"], 1)

    def test_two_aliases_at_one_timestamp_do_not_count_as_two_hits(self):
        rows = match_references({"V1": reference(10, 10)}, {10: [observed()]}, {1})
        self.assertEqual(rows["V1"]["mapping_status"], "weak_geometry")
        self.assertEqual(rows["V1"]["candidates"][0]["at_least_0_30_frames"], 1)

    def test_predictions_and_never_confirmed_tracks_do_not_support_match(self):
        rows = match_references({"V1": reference(10, 12)}, {
            10: [observed(visible=False), observed(2)],
            12: [observed(visible=False), observed(2)],
        }, {1})
        self.assertEqual(rows["V1"]["mapping_status"], "weak_geometry")
        self.assertEqual([candidate["source_track_id"] for candidate in rows["V1"]["candidates"]], [2])

    def test_disjoint_switch_is_not_accepted_as_one_vehicle(self):
        rows = match_references({"early": reference(10, 12), "late": reference(20, 25, box=RIGHT)}, {
            10: [observed()], 12: [observed()], 20: [observed(box=RIGHT)], 25: [observed(box=RIGHT)],
        }, {1})
        self.assertEqual({row["mapping_status"] for row in rows.values()}, {"ambiguous_shared_track"})
        self.assertTrue(all(row["source_track_id"] is None for row in rows.values()))

    def test_clear_same_frame_dominance_rejects_incidental_other_identity(self):
        near_left = [0.14, 0.10, 0.34, 0.30]
        rows = match_references({"V1": reference(10, 12), "V2": reference(10, 12, box=near_left)},
                                {10: [observed(label="bicycle")], 12: [observed(label="bicycle")]}, {1})
        self.assertEqual(rows["V1"]["source_track_id"], 1)
        self.assertIsNone(rows["V2"]["source_track_id"])

    def test_single_high_rival_at_a_different_time_requires_identity_review(self):
        rows = match_references({"V1": reference(10, 12), "V2": reference(15, box=RIGHT)},
                                {10: [observed()], 12: [observed()], 15: [observed(box=RIGHT)]}, {1})
        self.assertEqual(rows["V1"]["mapping_status"], "ambiguous_shared_track")

    def test_second_track_with_separate_high_observation_is_a_possible_fragment(self):
        rows = match_references({"V1": reference(10, 12, 15)},
                                {10: [observed()], 12: [observed()], 15: [observed(2)]}, {1, 2})
        self.assertEqual(rows["V1"]["mapping_status"], "ambiguous_multiple_tracks")

    def test_ambiguous_overlapping_references_do_not_share_track(self):
        rows = match_references({"V1": reference(10, 12), "V2": reference(10, 12)},
                                {10: [observed()], 12: [observed()]}, {1})
        self.assertTrue(all(row["source_track_id"] is None for row in rows.values()))

    def test_direct_neighbor_swap_is_detected_even_when_refs_skip_the_frame(self):
        switches = observed_identity_switches({1: LEFT, 2: RIGHT}, {1: RIGHT, 2: LEFT})
        self.assertEqual(set(switches), {1, 2})
        self.assertEqual(switches[1]["other_tracks"], [{
            "other_track_id": 2, "old_box_forward_iou": 1., "new_box_backward_iou": 1.,
        }])

    def test_ordinary_motion_and_disjoint_jump_without_a_neighbor_are_distinct(self):
        slightly_moved = [0.12, 0.10, 0.32, 0.30]
        self.assertEqual(observed_identity_switches({1: LEFT}, {1: slightly_moved}), {})
        self.assertEqual(observed_identity_switches({1: LEFT}, {1: RIGHT}), {})


if __name__ == "__main__":
    unittest.main()
