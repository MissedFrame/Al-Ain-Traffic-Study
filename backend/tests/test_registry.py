"""Registry API integration tests using only an explicitly isolated PG schema."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import threading
import unittest
from uuid import UUID, uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from sqlalchemy import event, select

from postgres_test_helper import isolated_postgres_schema
from traffic_api.models import (
    AnalysisSession,
    Camera,
    ModelVersion,
    Site,
    VehicleClass,
    VehicleTrack,
)
from traffic_api.registry import create_registry_router


class RegistryApiTests(unittest.TestCase):
    def setUp(self):
        if not os.environ.get("TEST_DATABASE_URL"):
            raise unittest.SkipTest("Set TEST_DATABASE_URL for isolated PostgreSQL registry tests")
        self.schema_scope = isolated_postgres_schema()
        self.schema, self.engine, self.session_factory = self.schema_scope.__enter__()
        self.addCleanup(self.schema_scope.__exit__, None, None, None)
        self.state = {"pipeline_running": False, "control_allowed": True}
        self.action_lock = threading.RLock()
        self.persistence = {
            "status": "ok", "pending": 0, "error": None,
            "dropped_count": 2, "last_success_at": "2026-11-06T12:34:56+04:00",
            "outbox_pending_bytes": 16384, "outbox_disk_bytes": 32768,
            "oldest_pending_age_seconds": 12.34567,
        }
        app = FastAPI()

        def require_control(request: Request) -> None:
            if not self.state["control_allowed"]:
                raise HTTPException(status_code=403, detail="Control denied")
            if request.headers.get("content-type", "").split(";", 1)[0] != "application/json":
                raise HTTPException(status_code=415, detail="JSON required")

        app.include_router(create_registry_router(
            session_factory=self.session_factory,
            require_control=require_control,
            action_lock=self.action_lock,
            pipeline_running=lambda: self.state["pipeline_running"],
            stream_path="alain-camera-01",
            persistence_status=lambda: self.persistence,
        ))
        self.client = TestClient(app, client=("127.0.0.1", 50000))
        self.addCleanup(self.client.close)

    def create_site(self, name="Al Ain test site") -> dict:
        response = self.client.post("/api/sites", json={"name": name})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["site"]

    def create_camera(self, site_id: str, name: str, media_path: str) -> dict:
        response = self.client.post("/api/cameras", json={
            "site_id": site_id, "name": name, "media_path": media_path,
        })
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["camera"]

    def seed_tracks(self, camera_id: str, labels: list[str | None]) -> None:
        started = datetime(2026, 11, 1, 10, 0, tzinfo=timezone.utc)
        with self.session_factory() as session:
            camera = session.get(Camera, UUID(camera_id))
            assert camera is not None
            model = ModelVersion(
                version=f"test-{uuid4()}", weights_ref="local/test.onnx",
                license_id="AGPL-3.0-only", settings={"input_size": 640},
            )
            vehicle_class = session.get(VehicleClass, "car")
            if vehicle_class is None:
                vehicle_class = VehicleClass(code="car", label="Car")
                session.add(vehicle_class)
            session.add(model)
            session.flush()
            analysis_session = AnalysisSession(
                camera_id=camera.id, model_version_id=model.id, started_at=started,
            )
            session.add(analysis_session)
            session.flush()
            for index, label in enumerate(labels):
                at = started + timedelta(minutes=index)
                session.add(VehicleTrack(
                    camera_id=camera.id,
                    session_id=analysis_session.id if label is not None else None,
                    source_track_id=index + 1 if label is not None else None,
                    model_version_id=model.id,
                    vehicle_class_code=vehicle_class.code,
                    observed_label=label,
                    started_at=at,
                    last_seen_at=at + timedelta(seconds=2) if label is not None else None,
                    observation_count=3,
                    first_frame_id=1 if label is not None else None,
                    last_frame_id=3 if label is not None else None,
                    last_box={"left": 0.1, "top": 0.2, "right": 0.3, "bottom": 0.4},
                    end_reason="timeout" if index == 0 else None,
                    confidence=0.91,
                ))
            session.commit()

    def test_sites_and_cameras_create_list_and_validation(self):
        self.state["control_allowed"] = False
        denied = self.client.post("/api/sites", json={"name": "Not allowed"})
        self.assertEqual(denied.status_code, 403)
        self.state["control_allowed"] = True

        bad_timezone = self.client.post("/api/sites", json={"name": "Bad timezone", "timezone_name": "Not/AZone"})
        self.assertEqual(bad_timezone.status_code, 422)
        site = self.create_site("Al Ain center")
        self.assertEqual(site["timezone_name"], "Asia/Dubai")
        duplicate_site = self.client.post("/api/sites", json={"name": "Al Ain center"})
        self.assertEqual(duplicate_site.status_code, 409)
        self.assertEqual(self.client.get("/api/sites").json()["items"][0]["name"], "Al Ain center")

        missing_site = self.client.post("/api/cameras", json={
            "site_id": str(uuid4()), "name": "Camera", "media_path": "other-camera",
        })
        self.assertEqual(missing_site.status_code, 404)
        unsafe_path = self.client.post("/api/cameras", json={
            "site_id": site["id"], "name": "Camera", "media_path": "../secret",
        })
        self.assertEqual(unsafe_path.status_code, 422)
        camera = self.create_camera(site["id"], "West approach", "alain-camera-01")
        duplicate_path = self.client.post("/api/cameras", json={
            "site_id": site["id"], "name": "Second name", "media_path": "alain-camera-01",
        })
        self.assertEqual(duplicate_path.status_code, 409)
        listed = self.client.get("/api/cameras").json()
        self.assertEqual(listed["active_camera_id"], None)
        self.assertEqual(listed["items"][0]["id"], camera["id"])
        self.assertTrue(listed["items"][0]["can_activate"])

    def test_camera_activation_is_explicit_stopped_and_singleton(self):
        site = self.create_site()
        first = self.create_camera(site["id"], "USB stream", "alain-camera-01")
        second = self.create_camera(site["id"], "Other camera metadata", "other-camera")
        self.assertIsNone(self.client.get("/api/registry/status").json()["active_camera_id"])

        unsupported = self.client.post(f"/api/cameras/{second['id']}/activate", json={})
        self.assertEqual(unsupported.status_code, 409)
        self.assertIn("not supported", unsupported.json()["detail"])

        self.state["pipeline_running"] = True
        running = self.client.post(f"/api/cameras/{first['id']}/activate", json={})
        self.assertEqual(running.status_code, 409)
        self.assertIsNone(self.client.get("/api/registry/status").json()["active_camera_id"])

        self.state["pipeline_running"] = False
        activated = self.client.post(f"/api/cameras/{first['id']}/activate", json={})
        self.assertEqual(activated.status_code, 200, activated.text)
        self.assertEqual(activated.json()["active_camera"]["id"], first["id"])
        status = self.client.get("/api/registry/status").json()
        self.assertEqual(status["active_camera_id"], first["id"])
        self.assertTrue(status["can_activate"])
        self.assertEqual(status["reason"], None)

        switched = self.client.post(f"/api/cameras/{first['id']}/activate", json={})
        self.assertEqual(switched.status_code, 200)
        with self.session_factory() as session:
            active_ids = session.scalars(select(Camera.id).where(Camera.is_active.is_(True))).all()
        self.assertEqual(active_ids, [UUID(first["id"])])

    def test_viewers_share_aggregate_but_receive_fresh_queue_alerts(self):
        queries = []

        def record(connection, cursor, statement, parameters, context, executemany):
            if 'GROUP BY vehicle_tracks.observed_label' in statement:
                queries.append(statement)

        event.listen(self.engine, 'before_cursor_execute', record)
        self.addCleanup(event.remove, self.engine, 'before_cursor_execute', record)
        first = self.client.get('/api/registry/status').json()['persistence']
        self.assertFalse(first['disk_warning'])
        self.persistence.update(disk_warning=True, outbox_warning=True, outbox_seconds_remaining=35,
                                disk_free_bytes='private path')
        second = self.client.get('/api/registry/status').json()['persistence']
        self.assertTrue(second['disk_warning'])
        self.assertTrue(second['outbox_warning'])
        self.assertEqual(second['outbox_seconds_remaining'], 35)
        self.assertIsNone(second['disk_free_bytes'])
        self.assertEqual(len(queries), 1)

    def test_tracks_are_filtered_paginated_and_keep_generic_labels(self):
        site = self.create_site()
        camera = self.create_camera(site["id"], "North road", "alain-camera-01")
        other_camera = self.create_camera(site["id"], "Other metadata", "other-camera")
        self.seed_tracks(camera["id"], [None, "car", "motorcycle"])
        self.seed_tracks(other_camera["id"], ["truck"])
        self.client.post(f"/api/cameras/{camera['id']}/activate", json={})

        status = self.client.get("/api/registry/status").json()
        self.assertEqual(status["persistence"]["saved_tracks"], 4)
        self.assertEqual(status["persistence"]["saved_by_label"]["car"], 1)
        self.assertEqual(status["persistence"]["saved_by_label"]["motorcycle"], 1)
        self.assertEqual(status["persistence"]["saved_by_label"]["truck"], 1)
        self.assertEqual(status["persistence"]["status"], "ok")
        self.assertEqual(status["persistence"]["dropped_count"], 2)
        self.assertEqual(status["persistence"]["last_success_at"], "2026-11-06T08:34:56+00:00")
        self.assertEqual(status["persistence"]["outbox_pending_bytes"], 16384)
        self.assertEqual(status["persistence"]["outbox_disk_bytes"], 32768)
        self.assertEqual(status["persistence"]["oldest_pending_age_seconds"], 12.346)

        # The error is transient, but dropped_count remains sticky and arbitrary
        # persistence callback details (which could contain a URL) stay private.
        self.persistence.update(
            status="error", pending=1, error="postgresql://secret@example/db",
            outbox_pending_bytes=-1, outbox_disk_bytes="invalid",
            oldest_pending_age_seconds=float("nan"),
        )
        degraded = self.client.get("/api/registry/status").json()["persistence"]
        self.assertEqual(degraded["status"], "error")
        self.assertEqual(degraded["dropped_count"], 2)
        self.assertEqual(degraded["outbox_pending_bytes"], 0)
        self.assertEqual(degraded["outbox_disk_bytes"], 0)
        self.assertIsNone(degraded["oldest_pending_age_seconds"])
        self.assertNotIn("postgresql://", degraded["error"])

        first_page = self.client.get("/api/tracks", params={"camera_id": camera["id"], "limit": 2}).json()
        self.assertEqual(len(first_page["items"]), 2)
        self.assertTrue(first_page["next_cursor"])
        self.assertEqual({item["observed_label"] for item in first_page["items"]}, {"car", "motorcycle"})
        second_page = self.client.get("/api/tracks", params={
            "camera_id": camera["id"], "limit": 2, "cursor": first_page["next_cursor"],
        }).json()
        self.assertEqual(len(second_page["items"]), 1)
        self.assertIsNone(second_page["items"][0]["session_id"])
        self.assertIsNone(second_page["items"][0]["source_track_id"])
        self.assertIsNone(second_page["items"][0]["observed_label"])
        self.assertIsNone(second_page["next_cursor"])

        default_camera = self.client.get("/api/tracks", params={"limit": 10}).json()
        self.assertEqual(len(default_camera["items"]), 3)
        self.assertEqual(self.client.get("/api/tracks", params={"camera_id": str(uuid4())}).status_code, 404)
        self.assertEqual(self.client.get("/api/tracks", params={"camera_id": camera["id"], "limit": 101}).status_code, 422)
        self.assertEqual(self.client.get("/api/tracks", params={"camera_id": camera["id"], "cursor": "bad"}).status_code, 422)


if __name__ == "__main__":
    unittest.main()
