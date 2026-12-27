"""Safety checks for camera motion, nighttime ID reuse and partial side views."""

import unittest

from study_classification.field_continuity import Point
from study_classification import field_vertical as vertical


LINE = [0.5, 0.1, 0.5, 0.9]


def point(n, x, width=0.08, bottom=0.6):
    return Point(
        n * 40000, x, bottom - 0.04, width, 0.08, n, (x - width / 2, bottom - 0.08, x + width / 2, bottom)
    )


def passage(tid=1, n=5, label="UNKNOWN"):
    return dict(
        track_id=tid,
        elapsed_us=n * 40000 + 20000,
        frame_before=n,
        frame_after=n + 1,
        trial=label,
        direction="positive_to_negative",
        reason="original",
    )


def path(step=0.014, width=0.08, bottom=0.6, length=12):
    return [point(n, 0.5 + (n - 5.5) * step, width, bottom) for n in range(1, length + 1)]


def observations(points, label="car", conf=0.85):
    return [(p.frame, p.us, [[label, conf, *p.box, "00" * 48]]) for p in points]


def replay(points, *, night=True, events=(), tracks=None, label="car", conf=0.85, decisions=None):
    hits = list(vertical.crossings(LINE, observations(points, label, conf)))
    control = dict(events=events, line=LINE, rejected=[])
    tracks = tracks or {}
    decisions = decisions or {k: dict(trial="UNKNOWN") for k in tracks}
    return vertical._reconcile(control, tracks, decisions, hits, {}, night)


class VerticalTests(unittest.TestCase):
    def test_stationary_queue_with_pan_and_moving_neighbor(self):
        shifts = {n: 0.014 for n in range(2, 13)}
        veto = vertical.pan_artifact(path(), passage(), shifts, 0.5)
        self.assertEqual(veto["reason"], "camera_pan")
        self.assertIsNone(vertical.pan_artifact(path(0.026), passage(), shifts, 0.5))
        self.assertIsNone(vertical.pan_artifact(path(), passage(), {}, 0.5))
        shifts[6] = None
        self.assertIsNone(vertical.pan_artifact(path(), passage(), shifts, 0.5))

    def test_sparse_bg_support_abstains(self):
        import numpy as np

        flat = np.zeros((160, 256), dtype=np.uint8)
        self.assertIsNone(vertical.background_shift(flat, flat, []))
        img = np.random.default_rng(1).integers(0, 255, (288, 512), dtype=np.uint8)
        shifted = np.roll(img, 6, axis=1)
        self.assertAlmostEqual(vertical.background_shift(img, shifted, []), 6 / 512, places=3)
        self.assertIsNone(vertical.background_shift(img, shifted, [(0, 0, 1, 1)]))

    def test_scale_break_is_local_to_one_event(self):
        samples = [point(1, 0.42, 0.04), point(2, 0.425, 0.04), point(5, 0.56, 0.16)]
        event = dict(passage(n=2), frame_after=5)
        veto = vertical.pan_artifact(samples, event, {i: 0.003 for i in range(2, 6)}, 0.5)
        self.assertEqual(veto["reason"], "motion_discontinuity")
        self.assertIsNone(vertical.pan_artifact(samples[:2], event, {}, 0.5))

    def test_box_jitter_requires_reversals_and_reliable_motion(self):
        centers = [0.51, 0.51, 0.51, 0.51, 0.499, 0.51, 0.51, 0.51, 0.49, 0.49, 0.49, 0.49]
        points = [point(n, x, 0.08 if n % 2 else 0.16) for n, x in enumerate(centers, 1)]
        shifts = {n: 0 for n in range(2, 13)}
        self.assertEqual(vertical.pan_artifact(points, passage(), shifts, 0.5)["reason"], "box_oscillation")
        self.assertIsNone(vertical.pan_artifact(points, passage(), {}, 0.5))
        self.assertIsNone(vertical.pan_artifact(path(), passage(), shifts, 0.5))

    def test_jump_requires_inconsistent_motion(self):
        fast = path(0.05, 0.015)
        self.assertFalse(vertical.roof_jump(fast, passage()))
        leap = [point(n, 0.36 if n <= 5 else 0.68, 0.05) for n in range(1, 11)]
        self.assertTrue(vertical.roof_jump(leap, passage()))
        self.assertFalse(vertical.roof_jump(path(), passage()))

    def test_cross_lane_rejection_requires_two_confirmed_neighbors(self):
        e = passage()
        lookup = {1: {5: point(5, 0.49, bottom=0.35), 6: point(6, 0.51, bottom=0.6)}}
        first = (210000, 0.35, [(e, [2, 3, 4]), (passage(2), [1, 2, 3, 4, 5])])
        last = (230000, 0.6, [(e, [7, 8, 9]), (passage(3), [6, 7, 8, 9, 10])])
        self.assertFalse(vertical._lane_switch(e, lookup, [first]))
        self.assertTrue(vertical._lane_switch(e, lookup, [first, last]))
        last[-1][1][0]["track_id"] = 2
        self.assertFalse(vertical._lane_switch(e, lookup, [first, last]))

    def test_short_or_out_of_segment_tracks_are_never_added(self):
        self.assertFalse(replay(path(bottom=0.94))["events"])
        self.assertFalse(replay(path(length=8))["events"])
        self.assertFalse(replay(path(0.002))["events"])
        self.assertFalse(replay(path(), conf=0.45)["events"])
        self.assertFalse(replay(path(), label="ambiguous")["events"])

    def test_new_overhead_path_uses_only_observed_frames(self):
        result = replay(path())
        self.assertEqual(result["counts"], {"LV": 1})
        (event,) = result["events"]
        self.assertEqual((event["frame_before"], event["frame_after"]), (5, 6))
        (record,) = result["line_evidence"]
        self.assertEqual([r[0] for r in record["support"]], list(range(1, 13)))
        self.assertTrue(all(r[2] == "LV" for r in record["support"]))

    def test_ambiguous_roofs_and_accepted_labels_preserved(self):
        for label in ("HV", "UNKNOWN"):
            result = replay(path(), events=[passage(label=label)], tracks={1: path()})
            self.assertEqual(result["counts"], {label: 1})
            self.assertFalse(result["line_evidence"])

    def test_confirmed_roof_can_resolve_one_unknown_with_no_conflict(self):
        views = [
            dict(us=n * 40000, cover=0, roof=dict(raw="car", confidence=0.85, overlap=0.88))
            for n in (1, 5, 10)
        ]
        decisions = {1: dict(trial="UNKNOWN", passage_check=dict(views=views))}
        for expected in ("LV", "UNKNOWN"):
            result = replay(path(), events=[passage()], tracks={1: path()}, decisions=decisions)
            self.assertEqual(result["counts"], {expected: 1})
            views[-1]["roof"]["raw"] = "van"

    def test_side_recovery_needs_heavy_obstruction_or_confirmed_bus(self):
        sequence = path(0.04, 0.23)
        sequence = [p._replace(h=0.21, box=(p.box[0], 0.39, p.box[2], 0.60)) for p in sequence]
        self.assertFalse(replay(sequence, night=False)["events"])
        self.assertFalse(replay(sequence, night=False, label="bus")["events"])
        heavy = {2: dict(trial="HV")}
        result = replay(sequence, night=False, tracks={2: sequence}, decisions=heavy, label="bus")
        self.assertEqual(result["counts"], {"HV": 1})
        screen = [
            point(n, 0.5, 0.35, 0.73)._replace(h=0.4, box=(0.325, 0.33, 0.675, 0.73)) for n in (6, 7, 8)
        ]
        result = replay(sequence, night=False, tracks={2: screen}, decisions=heavy)
        self.assertEqual(result["counts"], {"LV": 1})
        self.assertEqual(result["line_evidence"][0]["screened_frames"], [6, 7, 8])

    def test_horizontal_and_other_profiles_unchanged(self):
        control = {"events": [passage()]}
        for mode, line in (("standard", LINE), ("overhead", [0.1, 0.2, 0.85, 0.2])):
            self.assertIs(vertical.review(None, dict(line=line), None, control, None, None, mode), control)
