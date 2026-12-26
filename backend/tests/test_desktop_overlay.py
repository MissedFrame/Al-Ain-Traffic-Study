"""Annotation geometry must be bound to the sealed clip, session and original track IDs."""
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import test_field_export as field
from traffic_api.desktop_overlay import _packet_times
from traffic_api.desktop_review import review_router
from vision.field_geometry import FrameGeometry


class DesktopOverlayTests(unittest.TestCase):
    def setUp(self):
        self.field = field.FieldExportTests()
        self.field.setUp()
        self.addCleanup(self.field.doCleanups)
        self.field.fixture()
        app = FastAPI()
        app.include_router(review_router(self.field.home))
        self.client = self.enterContext(TestClient(app))
        with self.field.store.db() as db:
            self.epoch, self.sha = db.execute("SELECT epoch,sha FROM segments WHERE seq=1").fetchone()
        self.box = [0.1, 0.15, 0.7, 0.9]

    def get(self, seq=1, **kwargs):
        params = {**self.field.query, "sha": self.sha, **kwargs}
        return self.client.get(f"/api/field/cam01/studio/{self.epoch}/{seq}/overlay", params=params)

    def geometry(self, first=3, track=1):
        capture = FrameGeometry(first)
        capture.append(2000000, [(track, self.box)])
        capture.append(2000011, [(track, self.box)])
        return capture.export()["frame_geometry"]

    def store(self, seq=1, **kwargs):
        with self.field.store.db() as db:
            row = db.execute("SELECT result FROM segments WHERE seq=?", (seq,)).fetchone()
            data = json.loads(row[0])
            data.update(kwargs)
            db.execute("UPDATE segments SET result=? WHERE seq=?", (json.dumps(data), seq))

    def test_recorded_class_is_final_and_review_is_separate(self):
        self.enterContext(patch('traffic_api.desktop_overlay._packet_times', return_value=[0, 11]))
        self.store(seq=0, frame_geometry=self.geometry(first=1))
        response = self.get(0)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        data = response.json()
        self.assertEqual(data["tracks"], [dict(track_id=1, automatic="UNKNOWN", manual=None, itc_class="UNKNOWN")])
        self.assertEqual((data["source"], data["mode"]), ("recorded", "full"))
        self.assertEqual(data["pts_us"], [0, 11])
        self.assertEqual(data["frames"], [dict(index=i, boxes=[[1, *self.box]]) for i in (0, 1)])
        self.assertEqual(self.field.client.post(field.BASE + "/review", json=self.field.intent).status_code, 200)
        self.assertEqual(self.get(0).json()["tracks"], [dict(track_id=1, automatic="UNKNOWN", manual="HV",
                                                              itc_class="UNKNOWN")])
        body = dict(self.field.intent, revision=1, label="RIGID2")
        self.assertEqual(self.field.client.post(field.BASE + "/review", json=body).status_code, 200)
        self.assertEqual(self.get(0).json()["tracks"][0]["itc_class"], "RIGID2")
        body.update(revision=2, label="3W")
        self.assertEqual(self.field.client.post(field.BASE + "/review", json=body).status_code, 200)
        item, = self.get(0).json()["tracks"]
        self.assertEqual((item["manual"], item["itc_class"]), ("3W", "UNKNOWN"))

    def test_nonzero_start_and_invalid_container_timing(self):
        self.store(frame_geometry=self.geometry())
        with patch("traffic_api.desktop_overlay._packet_times", return_value=[760000, 760011]):
            result = self.get().json()
            self.assertEqual(result["pts_us"], [760000, 760011])
            self.assertTrue(result["timing_verified"])
        self.store(seq=0, frame_geometry=self.geometry(first=1))
        with patch("traffic_api.desktop_overlay._packet_times", return_value=[760000, 800000]):
            result = self.get(0).json()
            self.assertEqual(result["pts_us"], [])
            self.assertFalse(result["timing_verified"])
            self.assertEqual(len(result["frames"]), 2)

    def test_sparse_uses_only_observed_evidence(self):
        with patch("traffic_api.desktop_overlay._packet_times", return_value=[0, 1000000]):
            result = self.get().json()
            self.assertEqual(result["mode"], "sparse")
            self.assertEqual(result["source"], "evidence")
            self.assertEqual(result["frames"], [dict(index=0, boxes=[[1, *self.box]])])
            self.assertEqual(self.get(0).json()["frames"], [])

    def test_unsorted_packet_times_are_in_presentation_order_or_unavailable(self):
        for raw, times in ((b"0.000011,__\n0,K_\n-1,_D\n", [0, 11]),
                           (b"0,K_\n0,__\n", []), (b"N/A,__\n", []), (b"0,K_\n", [])):
            probe = SimpleNamespace(returncode=0, stderr=b"", stdout=raw)
            with patch("traffic_api.desktop_overlay.subprocess.run", return_value=probe):
                self.assertEqual(_packet_times(self.field.last, 2), times)

    def test_replayed_geometry_bound_to_original(self):
        path = self.field.home / "overlays" / "cam01" / self.epoch / "1.json"
        path.parent.mkdir(parents=True)
        payload = dict(version=1, session_id=self.field.sid, sha=self.sha, camera="cam01",
                       epoch=self.epoch, seq=1, frame_geometry=self.geometry())
        path.write_text(json.dumps(payload))
        self.assertEqual(self.get().json()["source"], "replayed")
        for key in ("camera", "seq", "session_id", "sha", "epoch", "version"):
            path.write_text(json.dumps({**payload, key:"wrong"}))
            self.assertEqual(self.get().status_code, 409)
        self.store(frame_geometry=self.geometry())
        self.assertEqual(self.get().json()["source"], "recorded")

    def test_mismatched_or_missing_observations_are_rejected(self):
        partial = FrameGeometry(3)
        partial.append(2000000, [(1, self.box)])
        partial.append(3000000, [])
        for item in (self.geometry(first=1), self.geometry(track=2), partial.export()["frame_geometry"],
                     {**self.geometry(), "data": "invalid"}):
            self.store(frame_geometry=item)
            self.assertEqual(self.get().status_code, 409)
        self.store(frame_geometry=self.geometry(), session_id="other-session")
        self.assertEqual(self.get().status_code, 409)

    def test_changed_or_unsealed_recording_is_rejected(self):
        self.assertEqual(self.get(sha="0"*64).status_code, 409)
        self.assertEqual(self.get(shift_id="other").status_code, 409)
        self.field.last.write_bytes(b"changed")
        self.assertEqual(self.get().status_code, 409)
        with self.field.store.db() as db:
            db.execute("UPDATE segments SET state='queued' WHERE seq=1")
        self.assertEqual(self.get(0).status_code, 409)
