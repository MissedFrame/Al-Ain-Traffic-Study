"""Camera-local gate evidence, real tracking and voting with synthetic detections."""

from datetime import timedelta
import unittest

import test_field_worker as fixture
from vision.field_state import CameraState, ORIGIN


def profile(kind="turning", start=0.5, end=0.56, **changes):
    gates = [
        dict(name="North", line=[0, start, 1, start], enter_direction="negative_to_positive"),
        dict(name="Ramp", line=[0, end, 1, end], enter_direction="positive_to_negative"),
    ]
    return (
        dict(
            kind=kind,
            gates=gates,
            routes=[dict(origin="North", destination="Ramp", turn="right")] if kind == "turning" else [],
        )
        | changes
    )


class FieldMovementTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture.FieldWorkerTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.addCleanup(self.fixture.tearDown)

    def process(self, movement, **kwargs):
        return self.fixture.engine.process(self.fixture.request(movement=movement, **kwargs))

    def test_session_path_spans_segments_no_duplicate_and_full_clock_evidence(self):
        timing = dict(
            calibration_id="survey-01",
            clock_offset_ms=-300,
            sync_checked_at="2026-01-01T00:00:00Z",
            sync_uncertainty_ms=15,
        )
        a = self.process(profile(), **timing)
        b = self.process(profile(), seq=1, **timing)
        c = self.process(profile(), seq=2, **timing)
        self.assertEqual(a["session_id"], c["session_id"])
        self.assertEqual(a["movement_quality"]["pending_entries"], 1)
        self.assertEqual(a["movements"], [])
        self.assertEqual(c["movements"], [])
        self.assertEqual(c["crossings"], 1)
        self.assertEqual(c["movement_counts"]["LV"], 1)
        self.assertEqual(c["movement_quality"]["pending_entries"], 0)
        self.assertEqual({key: b[key] for key in timing}, timing)
        (event,) = b["movements"]
        self.assertEqual((event["origin"], event["destination"], event["turn"]), ("North", "Ramp", "right"))
        self.assertEqual((event["entry_elapsed_us"], event["exit_elapsed_us"]), (215000, 515000))
        self.assertEqual((event["entry_frame"], event["exit_frame"]), (7, 14))
        self.assertEqual((event["movement_index"], event["track_id"]), (1, 1))

    def test_unknown_review_near_gates_without_counting_line_and_later_revision(self):
        config = profile("weaving", 0.48, 0.51)
        a = self.process(config, line=None, crossing_review=True)
        b = self.process(config, line=None, crossing_review=True, seq=1)
        self.assertIsNone(a["crossings"])
        self.assertEqual(a["movements"][0]["turn"], "weaving")
        self.assertEqual(a["movement_counts"]["UNKNOWN"], 1)
        self.assertEqual(a["review_candidates"][0]["track_id"], 1)
        self.assertTrue(a["review_candidates"][0]["frames"])
        self.assertEqual(b["movements"], [])
        self.assertEqual(b["movement_counts"]["UNKNOWN"], 0)
        self.assertEqual(b["movement_counts"]["LV"], 1)
        self.assertEqual(b["tracks_detail"][0]["movements"], 1)
        self.assertEqual(a["movements"][0]["study_class"], "UNKNOWN")

    def test_camera_and_session_fences(self):
        a = self.process(profile())
        b = self.process(profile(), camera="cam02")
        changed = self.process(profile(start=0.49), seq=1)
        broken = self.process(profile(), camera="cam02", seq=1, discontinuity=True)
        self.assertEqual(len({v["session_id"] for v in (a, b, changed, broken)}), 4)
        self.assertEqual(changed["session_break"], "geometry")
        self.assertEqual(broken["session_break"], "discontinuity")
        for item in (changed, broken):
            self.assertEqual(item["movements"], [])
            self.assertEqual(item["movement_quality"]["pending_entries"], 1)

    def test_unmapped_exit_is_not_inferred_as_through(self):
        wrong_map = profile(routes=[dict(origin="Ramp", destination="North", turn="through")])
        a = self.process(wrong_map, length=20)
        self.assertEqual(a["movements"], [])
        self.assertEqual(a["movement_quality"]["unmapped_routes"], 1)
        self.assertEqual([e["role"] for e in a["gate_events"]], ["entry", "exit"])

    def test_role_and_time_limits(self):
        restricted = profile("weaving")
        restricted["gates"][0]["role"] = "exit"
        a = self.process(restricted, length=20)
        self.assertEqual(a["movements"], [])
        self.assertEqual(a["movement_quality"]["wrong_direction"], 1)
        self.assertEqual(a["movement_quality"]["unmatched_exits"], 1)
        b = self.process(profile(max_travel_seconds=0.2), length=20, camera="cam02")
        self.assertEqual(b["movements"], [])
        self.assertEqual(b["movement_quality"]["expired_entries"], 1)
        self.assertEqual(b["movement_quality"]["unmatched_entries"], 1)
        self.assertEqual(b["movement_quality"]["unmatched_exits"], 1)

    def test_coincident_hits_cannot_resolve_route(self):
        config = profile()
        config["gates"][1]["line"] = [0.4, 0.5, 0.9, 0.5]
        a = self.process(config, length=20)
        self.assertEqual(a["movements"], [])
        self.assertEqual(a["movement_quality"]["ambiguous_gates"], 1)
        self.assertEqual(a["movement_quality"]["pending_entries"], 0)

    def test_ended_track_cannot_pair_with_a_different_identity(self):
        state = CameraState("cam01", "one", None, dict(movement=profile()))
        segment = state.segment()
        self.observe(segment, 1, [0.46, 0.47, 0.51, 0.52])
        self.observe(segment, 2, [0.52, 0.53, 0.57, 0.58], end_previous=True)
        result = segment.result()
        self.assertEqual(result["tracks"], 2)
        self.assertEqual(result["movements"], [])
        self.assertEqual(result["movement_quality"]["unmatched_entries"], 1)
        self.assertEqual(result["movement_quality"]["unmatched_exits"], 1)

    def test_occlusion_gap_cannot_connect_entry_and_exit(self):
        state = CameraState("cam01", "one", None, dict(movement=profile()))
        segment = state.segment()
        self.observe(segment, 1, [0.46, 0.47, 0.51, 0.52])
        state.last_us += 600_000
        self.observe(segment, 1, [0.52, 0.53, 0.57, 0.58])
        result = segment.result()
        self.assertEqual(result["movements"], [])
        self.assertEqual(result["movement_quality"]["observation_gaps"], 1)
        self.assertEqual(result["movement_quality"]["unmatched_entries"], 1)
        self.assertEqual(result["movement_quality"]["unmatched_exits"], 1)

    def test_reverse_weaving_and_explicit_u_turn(self):
        state = CameraState("cam01", "one", None, dict(movement=profile("weaving")))
        segment = state.segment()
        self.observe(segment, 1, [0.61, 0.59, 0.55, 0.54, 0.48, 0.47])
        (event,) = segment.result()["movements"]
        self.assertEqual((event["origin"], event["destination"]), ("Ramp", "North"))
        self.assertEqual(event["entry_direction"], "positive_to_negative")
        config = profile(routes=[dict(origin="North", destination="North", turn="u_turn")])
        state = CameraState("cam01", "one", None, dict(movement=config))
        segment = state.segment()
        self.observe(segment, 1, [0.46, 0.47, 0.51, 0.52, 0.48, 0.47])
        self.assertEqual(segment.result()["movements"][0]["turn"], "u_turn")

    @staticmethod
    def observe(segment, key, bottoms, end_previous=False):
        state = segment.state
        for i, bottom in enumerate(bottoms):
            end = [f"{state.session}:1"] if end_previous and i == 0 else []
            obj = dict(
                observed=True,
                confirmed=True,
                label="truck",
                track_id=f"{state.session}:{key}",
                box=[0.3, bottom - 0.2, 0.6, bottom],
            )
            elapsed = state.last_us + 40_000
            metadata = dict(
                objects=[obj],
                frame_id=state.frame_id + 1,
                session_id=state.session,
                tracking=dict(ended_ids=end),
            )
            segment.observe(metadata, ORIGIN + timedelta(microseconds=elapsed), elapsed)
