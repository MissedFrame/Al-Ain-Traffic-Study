"""Verify publication, timestamps and class accounting without neural network weights."""
import gzip
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from study_classification.field_vehicle_views import digest
from vision.field_geometry import iter_geometry
from vision.field_recording import analyze_import, reviewed_result, write_json


class RecordingTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        (self.folder / "review").mkdir()
        trace = self.folder / "frames.gz"
        with gzip.open(trace, "wt") as stream:
            for us in (0, 40000, 80000):
                stream.write(json.dumps([us, [[7, 1, .1, .2, .3, .5]]]) + "\n")
        identity = dict(source="media", session="same")
        line = [0, .5, 1, .5]
        primary = self.folder / "primary.json"
        write_json(primary, dict(
            frames=3, scene_profile="dense", session_id="same", source_info=dict(sha256="media"),
            counter_replay=dict(observations_sha256=digest(trace)), line=line, seconds=2,
            tracks_detail=[dict(track_id=7, study_class="UNKNOWN", reason="no_views")],
            counts={"UNKNOWN": 1}, crossing_counts={"UNKNOWN": 1},
        ))
        self.classes = dict(identity, input_sha256=digest(primary),
                            tracks=[dict(track=7, trial="3W", reason="three_wheeler_consensus", support=3)])
        crossing = dict(frame_before=1, frame_after=3, direction="negative_to_positive")
        self.final = dict(
            identity, trace=digest(trace), frames=3, line=line, links=[], rejected=[], policy="review",
            automatic=dict(input_sha256=digest(primary), mode="riders", review_seconds=4),
            events=[dict(crossing, track_id=7, elapsed_us=60000, trial="3W", reason="original", crossing_index=2),
                    dict(crossing, track_id=9, elapsed_us=30000, trial="MC", reason="gate_recovery")],
            counts={"MC": 1, "3W": 1}, line_evidence=[dict(
                action="added", track_id=9, label="MC",
                support=[[1, .95, "MC", .5, .3, .6, .4], [3, .94, "MC", .5, .4, .6, .6]],
            )],
        )

    def publish(self):
        write_json(self.folder / "review/classes.json", self.classes)
        write_json(self.folder / "final.json", self.final)
        return reviewed_result(self.folder)

    def test_recovered_crossings_and_track_labels_reach_overlay_and_export(self):
        result = self.publish()
        self.assertEqual([e["study_class"] for e in result["events"]], ["MC", "3W"])
        self.assertEqual([e["crossing_index"] for e in result["events"]], [1, 1])
        self.assertEqual(result["tracks"], sum(result["counts"].values()))
        self.assertEqual(result["crossings"], sum(result["crossing_counts"].values()))
        self.assertEqual(result["automatic_review"]["primary_crossing_counts"], {"UNKNOWN": 1})
        self.assertEqual(result["seconds"], 6)
        frames = list(iter_geometry(result["frame_geometry"]))
        self.assertEqual([(t, [k for k, *_ in boxes]) for _, t, boxes in frames],
                         [(0, [7, 9]), (40000, [7]), (80000, [7, 9])])

    def test_independent_records_cannot_be_mixed(self):
        self.final["session"] = "stale"
        self.assertRaises(ValueError, self.publish)

    def test_duplicated_recovery_id_rejected(self):
        self.final["line_evidence"][0]["track_id"] = 7
        self.assertRaises(ValueError, self.publish)

    def test_invalid_frames_cannot_enter_review_results(self):
        self.final["events"][0]["frame_after"] = 4
        self.assertRaises(ValueError, self.publish)

    def test_rejects_new_stage_when_original_input_changes(self):
        (self.folder / "primary.json").write_bytes((self.folder / "primary.json").read_bytes() + b" ")
        self.assertRaises(ValueError, self.publish)

    def test_multi_segment_analysis_cannot_request_a_recording_review(self):
        with patch("vision.field_recording.review_batch") as run:
            self.assertRaises(ValueError, analyze_import, None,
                              dict(sequence=1, line=self.final["line"], recording_review="riders"))
            run.assert_not_called()
