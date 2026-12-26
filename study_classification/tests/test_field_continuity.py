import gzip
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from study_classification import field_continuity as c

LINE = [0.2, 0.5, 0.8, 0.5]
GATE = c.counting_line(LINE)


def point(frame, bottom, x=0.5, w=0.08, h=0.1):
    return c.Point(
        (frame - 1) * 50000, x, bottom - h / 2, w, h, frame, (x - w / 2, bottom - h, x + w / 2, bottom)
    )


def lane(x=0.5, delay=0):
    return [point(f, 0.35 + 0.02 * (f - delay), x) for f in range(1, 25)]


def event(k, t=325000, label="LV", dr="negative_to_positive"):
    return dict(
        track_id=k, elapsed_us=t, direction=dr, frame_before=7, frame_after=8, trial=label, reason="original"
    )


class FieldContinuityTests(unittest.TestCase):
    def test_alternating_cab_requires_single_moving_contact(self):
        cab = [point(n, 0.425 + n * 0.01, w=0.08) for n in (3, 4, 5, 6, 10, 11, 12)]
        load = [point(n, 0.425 + n * 0.01, x=0.51, w=0.13, h=0.17) for n in (7, 8, 9, 12, 13)]
        # Together in frame 12, so they might be two different vehicles.
        self.assertFalse(c.alternating_cab(GATE, cab, load, 325000, 330000))
        load.pop(3)
        self.assertTrue(c.alternating_cab(GATE, cab, load, 325000, 330000))
        self.assertFalse(c.alternating_cab(GATE, cab, load, 325000, 400000))
        self.assertFalse(c.alternating_cab(GATE, cab, [p._replace(x=0.6) for p in load], 325000, 330000))
        self.assertFalse(c.alternating_cab(GATE, cab, [p._replace(y=p.y+0.03) for p in load], 325000, 330000))
        events = [event(1, label="MV"), event(2, 330000, label="UNKNOWN")]
        kept, removed = c.deduplicate(GATE, {1: cab, 2: load}, events)
        self.assertEqual(kept, events[:1])
        self.assertEqual(removed[0]["reason"], "alternating_cab")
        events[1]["trial"] = "LV"
        self.assertEqual(c.deduplicate(GATE, {1: cab, 2: load}, events)[0], events)

    def test_alternating_tracks_but_keep_genuine_return(self):
        path = lane()
        a, b = path[::2], path[1::2]
        back = event(1, 500000, dr="positive_to_negative")
        kept, removed = c.deduplicate(GATE, {1: a, 2: b}, [event(1), event(2, 355000), back])
        self.assertEqual((len(kept), len(removed)), (2, 1))
        self.assertIn(back, kept)

    def test_adjacent_follower_disagreement_and_weak_overlap(self):
        for other, e in [
            (lane(0.55), event(2)),
            (lane(delay=6), event(2, 625000)),
            (lane(), event(2, label="HV")),
            (lane()[:1], event(2)),
        ]:
            kept, removed = c.deduplicate(GATE, {1: lane(), 2: other}, [event(1), e])
            self.assertEqual(len(kept), 2)
            self.assertFalse(removed)

    def test_identity_switch_cannot_be_confirmed_from_the_tail(self):
        a = lane()
        b = lane(0.62)[:8] + a[8:]
        self.assertFalse(c.same_passage(GATE, a, b, 310000, 405000))

    def test_scale_discontinuity(self):
        path = [point(1, 0.41, h=0.045, w=0.05), point(4, 0.69, h=0.25, w=0.13)]
        self.assertTrue(c.identity_jump(path, 90000))
        self.assertFalse(c.identity_jump(lane(), 325000))

    def test_vertical_line_does_not_join_two_stopped_vehicles_after_dropout(self):
        gate = c.counting_line([0.5, 0.2, 0.5, 0.8])
        before = [point(i, 0.55, x=0.36) for i in (1, 2, 3)]
        after = [point(i, 0.38, x=0.64, h=0.05) for i in (10, 11, 12)]
        hit = event(1, t=275000, dr="positive_to_negative")
        kept, removed = c.deduplicate(gate, {1: before+after}, [hit])
        self.assertFalse(kept)
        self.assertEqual(removed[0]["reason"], "lateral_jump")
        moving = [point(i, 0.55 + (3-i)*0.024, x=0.36 - (3-i)*0.04) for i in (1, 2, 3)]
        self.assertFalse(c.lateral_jump(moving + after, 275000))
        self.assertFalse(c.lateral_jump(before + [point(i, 0.54, x=0.64) for i in (10, 11)], 275000))

    def test_reject_ambiguous_or_conflicting_successors(self):
        paths = {1: lane()[:6], 2: lane()[7:]}
        trials = {k: {"trial": "LV"} for k in (1, 2, 3)}
        self.assertEqual(list(c.candidates(paths, trials)), [(1, 2)])
        self.assertFalse(list(c.candidates(paths | {3: paths[2]}, trials)))
        trials[2]["trial"] = "HV"
        self.assertFalse(list(c.candidates(paths, trials)))

    def test_validated_gap_only(self):
        q = [point(f, 0.38 + 0.008 * f) for f in [*range(1, 7), *range(19, 25)]]
        self.assertEqual(list(c.bridge_windows({1: q}, GATE)), [(1, 6)])
        self.assertFalse(c.replay(GATE, q, 3))
        self.assertEqual(len(c.replay(dict(GATE, max_gap_seconds=1.0), q, 3)), 1)
        self.assertFalse(
            list(
                c.bridge_windows({1: q[:6] + [point(f, 0.54 + 0.01 * f, 0.65) for f in range(19, 25)]}, GATE)
            )
        )
        self.assertFalse(
            list(c.bridge_windows({1: q[:6] + [point(f, 0.54 + 0.005 * f) for f in range(30, 36)]}, GATE))
        )

    def test_dense_gap_requires_progress_and_same_lane(self):
        path = [point(i, 0.45 + 0.005 * i) for i in (1, 2, 3, 15, 16, 17)]
        self.assertEqual(list(c.dense_windows({4: path}, GATE)), [(4, 3)])
        self.assertFalse(
            list(
                c.dense_windows({4: path[:3] + [point(i, 0.45 + 0.005 * i, 0.7) for i in (15, 16, 17)]}, GATE)
            )
        )
        self.assertFalse(
            list(c.dense_windows({4: path[:3] + [point(i, 0.70 - 0.01 * i) for i in (15, 16, 17)]}, GATE))
        )
        self.assertFalse(list(c.dense_windows({4: path}, c.counting_line([0.5, 0.2, 0.5, 0.8]))))

    def test_precise_duplicate_keeps_existing_class_without_mutating_input(self):
        path = lane()
        left = event(1, label="UNKNOWN")
        right = event(2, 340000)
        longer = path[::2] + [point(n, 0.95) for n in range(25, 51)]
        kept, _ = c.deduplicate(GATE, {1: path, 2: longer}, [left, right])
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["class_source_id"], 2)
        self.assertEqual(kept[0]["trial"], "LV")
        self.assertEqual(left["trial"], "UNKNOWN")

    def test_aerial_evidence_must_be_local_and_independent(self):
        a, b = point(50, 0.45), point(66, 0.55)
        row = dict(
            frame=50,
            cover=0.0,
            us=a.us,
            aerial="car",
            aerial_score=0.9,
            zoom=dict(category="car", confidence=0.8, iou=0.75),
        )
        track = {"trial": "UNKNOWN", "views": [row, row.copy(), dict(row, us=0, frame=1)]}
        self.assertEqual(c.aerial_class(track, a, b), "UNKNOWN")
        track["views"].append(dict(row, us=b.us, frame=66))
        self.assertEqual(c.aerial_class(track, a, b), "LV")
        track["views"].append(dict(row, aerial="truck"))
        self.assertEqual(c.aerial_class(track, a, b), "UNKNOWN")

    def fixture(self, folder, x=0.5):
        trace = Path(folder) / "obs.gz"
        pts = lane(x)[:14]
        with gzip.open(trace, "wt") as f:
            for p in pts:
                k = 1 if p.frame <= 6 else 2
                boxes = [] if p.frame == 7 else [[k, p.frame >= (3 if k == 1 else 10), *p.box]]
                f.write(json.dumps([p.us, boxes]) + "\n")
        result = dict(
            source_info={"sha256": "fake"},
            session_id="cam",
            frames=14,
            session_frames=14,
            profile={"scene_profile": "dense"},
            line=LINE,
            events=[],
            counter_replay={"observations_sha256": c.digest(trace)},
            tracks_detail=[
                dict(track_id=k, first_frame=first, last_frame=last, label="car", study_class="LV")
                for k, first, last in [(1, 3, 6), (2, 10, 14)]
            ],
        )
        previous = dict(
            source="fake",
            session="cam",
            events=[],
            policy="field_passage_review_v1",
            tracks=[dict(track=k, trial="LV") for k in (1, 2)],
        )
        return result, previous, trace

    @patch.object(c, "appearance", return_value=(10, 10, 25))
    @patch.object(c, "pixels", return_value={(1, 2): [1, 2]})
    def test_replay_link_across_finite_line_and_appearance_veto(self, pixels, appearance):
        with tempfile.TemporaryDirectory() as folder:
            o, v, trace = self.fixture(folder)
            out = c.repair(o, v, None, trace)
            self.assertEqual(out["paths"], 1)
            self.assertEqual(out["counts"], {"LV": 1})
            self.assertEqual(out["events"][0]["reason"], "linked_crossing")
            self.assertFalse(v["events"])
            appearance.return_value = (45, 45, 25)
            self.assertEqual(c.repair(o, v, None, trace)["paths"], 2)
            appearance.return_value = (10, 10, 25)
            o, v, trace = self.fixture(folder, 0.1)
            self.assertFalse(c.repair(o, v, None, trace)["events"])

    def test_mismatched_media_trace_or_prior(self):
        with tempfile.TemporaryDirectory() as folder:
            o, v, trace = self.fixture(folder)
            with self.assertRaises(ValueError):
                c.repair(o, v, trace, trace)
            with self.assertRaises(ValueError):
                c.load_paths(o, dict(v, session="other"), trace)
            with self.assertRaises(ValueError):
                c.load_paths(o, dict(v, events=[event(1)]), trace)
            trace.write_bytes(b"other")
            with self.assertRaises(ValueError):
                c.load_paths(o, v, trace)
