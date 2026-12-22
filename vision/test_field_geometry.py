"""Small, CPU-only tests for stored confirmed geometry and historical replay."""

import base64
from contextlib import nullcontext
from datetime import timedelta
from fractions import Fraction
from io import BytesIO
import struct
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zlib

import vision
from vision import field_geometry as geometry
from vision.field_geometry import FrameGeometry, iter_geometry
from vision.field_state import CameraState, ORIGIN
from vision.field_worker import _fit_geometry, replay_geometry
from vision.worker import LatestFrameReader


BOX = [0.100001, 0.25, 0.600002, 0.75]


def metadata(session, frame_id, *items):
    return dict(session_id=session, frame_id=frame_id, objects=list(items), tracking={"ended_ids": []})


def observation(session, key, **fields):
    return dict(
        dict(observed=True, confirmed=True, label="car", track_id=f"{session}:{key}", box=BOX),
        **fields,
    )


def encoded(raw):
    return base64.b64encode(zlib.compress(raw)).decode("ascii")


class GeometryTests(unittest.TestCase):
    def test_confirmed_observed_vehicles_only_and_no_class_snapshot(self):
        state = CameraState("A", "epoch", None)
        session = state.session
        segment = state.segment()
        segment.observe(metadata(session, 1), ORIGIN, 0)
        items = [
            observation(session, 1, confirmed=False), observation(session, 2, observed=False),
            observation(session, 3, label="person"), observation(session, 4, label="bicycle"),
            observation(session, 5, box=[0.5, 0, 0.5, 1]),
            *(observation(session, i, label=label)
              for i, label in enumerate(("car", "bus", "motorcycle", "truck"), 6)),
        ]
        segment.observe(metadata(session, 2, *items), ORIGIN + timedelta(microseconds=41234), 41234)
        output = segment.result()
        data = output["frame_geometry"]
        self.assertEqual(data["observations"], 4)
        self.assertEqual([r["track_id"] for r in output["tracks_detail"]], [6, 7, 8, 9])
        self.assertEqual(list(iter_geometry(data)), [
            (1, 0, []), (2, 41234, [(tid, *BOX) for tid in (6, 7, 8, 9)])
        ])
        # Labels can change in later segments. Geometry has no stale class or vote fields.
        state.active[6].update(study_class="HV", reason="changed")
        self.assertEqual(segment.result()["frame_geometry"], data)
        tail = state.segment()
        tail.observe(metadata(session, 3), ORIGIN + timedelta(milliseconds=100), 100000)
        self.assertEqual(list(iter_geometry(tail.result()["frame_geometry"])), [(3, 100000, [])])

    def test_raw_encoded_and_combined_size_limits_never_publish_a_prefix(self):
        full = FrameGeometry(1)
        full.append(0, [(1, BOX)])
        untouched = full.export()["frame_geometry"]
        with patch.object(geometry, "MAX_ENCODED_BYTES", 8):
            self.assertEqual(full.export(), {"frame_geometry_error": "size_limit"})
        with patch.object(geometry, "MAX_RAW_BYTES", 31):
            full.append(12345, [])
            self.assertEqual(full.export(), {"frame_geometry_error": "size_limit"})
        record = dict(frame_geometry=untouched, checkpoint={"tracker": "x" * 256}, tracks=4)
        _fit_geometry(record)
        self.assertIn("frame_geometry", record)
        with patch("vision.field_worker.MAX_MESSAGE", 1280):
            _fit_geometry(record)
        self.assertNotIn("frame_geometry", record)
        self.assertEqual(record["frame_geometry_error"], "size_limit")
        self.assertEqual(record["checkpoint"], {"tracker": "x" * 256})
        self.assertEqual(record["tracks"], 4)

    def test_invalid_envelopes_compression_and_counts(self):
        sample = FrameGeometry(17)
        sample.append(1250000, [(1, BOX)])
        valid = sample.export()["frame_geometry"]
        compressed = base64.b64decode(valid["data"])
        for change in (
            {"version": 2}, {"version": True}, {"unexpected": 1}, {"encoding": "text"},
            {"first_frame": 0}, {"first_frame": False}, {"frames": 0}, {"frames": 1.0},
            {"observations": -1}, {"observations": 2}, {"observations": 10**9}, {"data": 12},
            {"data": "?"}, {"data": encoded(b"x" * 100000)},
            {"data": base64.b64encode(compressed[:-1]).decode()},
            {"data": base64.b64encode(compressed + compressed).decode()},
        ):
            with self.subTest(keys=list(change)), self.assertRaises(ValueError):
                list(iter_geometry(valid | change))
        with patch.object(geometry, "MAX_ENCODED_BYTES", 8), self.assertRaises(ValueError):
            list(iter_geometry(valid))

    def test_bad_ids_boxes_duplicates_times_and_frame_cardinality(self):
        payload = dict(version=1, encoding="zlib-base64", first_frame=3, frames=1, observations=1)
        head = struct.pack("<QH", 10, 1)
        box = struct.pack("<IIIII", 1, 0, 0, 1000000, 1000000)
        for raw, frames, observations in (
            (head + struct.pack("<IIIII", 0, 1, 1, 2, 2), 1, 1),
            (head + struct.pack("<IIIII", 2, 1, 1, 1, 2), 1, 1),
            (head + struct.pack("<IIIII", 2, 0, 0, 2, 1000001), 1, 1),
            (struct.pack("<QH", 1, 2) + box * 2, 1, 2),
            ((head + box) * 2, 2, 2),
            (struct.pack("<QH", 11, 0) + box, 1, 1),
            (struct.pack("<QH", 11, 2) + box, 1, 1),
            (struct.pack("<QH", 2**53, 1) + box, 1, 1),
        ):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                list(iter_geometry(dict(payload, data=encoded(raw), frames=frames, observations=observations)))


class ReplayTests(unittest.TestCase):
    def run_replay(self, state, pts, seconds):
        def analyze(captured, detector, tracker, ids, session):
            obj = observation(session, 7)
            return SimpleNamespace(metadata=metadata(session, captured.frame_id, obj))

        stream = SimpleNamespace(
            streams=SimpleNamespace(video=[SimpleNamespace()]),
            decode=lambda _: iter(SimpleNamespace(
                pts=p, time_base=Fraction(1, 90000), to_ndarray=lambda format: None,
            ) for p in pts),
        )
        reader = SimpleNamespace(LatestFrameReader=LatestFrameReader, analyze_frame=analyze)
        fake_av = SimpleNamespace(open=lambda *args, **kwargs: nullcontext(stream))
        with (
            patch.dict(sys.modules, {"av": fake_av}),
            patch.object(vision, "worker", reader),
            patch("vision.field_worker.OrderedVotes", side_effect=AssertionError("No GPU jobs permitted")),
        ):
            return replay_geometry(state, BytesIO(), seconds, object(), requests=1)

    def test_variable_native_pts_and_session_rollover(self):
        state = CameraState("cam01", "epoch", None)
        a = self.run_replay(state, [900000, 903003, 909009], 0.15)
        b = self.run_replay(state, [-2000, 1600], 0.08)
        self.assertEqual(a["uvh_samples"], 0)
        self.assertEqual(a["tracks_detail"][0]["study_class"], "UNKNOWN")
        self.assertEqual([(f, t) for f, t, _ in iter_geometry(a["frame_geometry"])],
                         [(1, 0), (2, 33367), (3, 100100)])
        self.assertEqual([(f, t) for f, t, _ in iter_geometry(b["frame_geometry"])],
                         [(4, 150000), (5, 190000)])
        self.assertEqual(b["session_frames"], 5)

    def test_nonmonotonic_source_pts_refused(self):
        for times in ([1, 2, 2], [10, 8]):
            with self.subTest(pts=times), self.assertRaises(ValueError):
                self.run_replay(CameraState("cam01", "epoch", None), times, 0.08)
