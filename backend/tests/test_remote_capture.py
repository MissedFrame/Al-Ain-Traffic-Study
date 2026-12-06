"""Remote capture API tests with inert supervisors and a synthetic worker."""

import base64
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from uuid import UUID, uuid4

from fastapi.testclient import TestClient

from test_api import FakeAnalysis, FakeCamera, FakePersistence
from test_live_frame_analysis import jpeg
from traffic_api.main import create_app
from traffic_api.models import Camera


INVITES = "/api/remote-admin/invites"
REMOTE = "/api/remote"
RUNS = REMOTE + "/runs/"


class CameraLookup:
    """In-memory substitute for the selected enabled registry lookup."""

    def __init__(self, viewpoint):
        self.viewpoint = viewpoint

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def get(self, model, camera_id):
        if model is Camera and camera_id == self.viewpoint.id:
            return self.viewpoint
        return None

    def scalar(self, query):
        camera_ids = [
            value for value in query.compile().params.values() if isinstance(value, UUID)
        ]
        if self.viewpoint.id in camera_ids and self.viewpoint.is_enabled:
            return self.viewpoint
        return None


class JournaledPersistence(FakePersistence):
    def __init__(self):
        super().__init__()
        self.browser_camera_ids = []
        self.frames = []
        self.close_session = None
        self.close_received = Event()
        self.journal_ready = Event()
        self.journal_ready.set()
        self.other_journal_session = str(uuid4())

    def prepare_browser_capture(self, camera_id, *, weights_path, model_sha256, model_profile):
        self.browser_camera_ids.append(camera_id)
        return camera_id

    def submit_frame(self, frame):
        self.frames.append(frame)
        return True

    def end_session(self, session_id, reason):
        self.close_session = str(session_id)
        self.close_received.set()
        return True

    def snapshot(self):
        data = super().snapshot()
        if self.close_session is not None:
            journaled_id = self.close_session if self.journal_ready.is_set() else self.other_journal_session
            data["session_close"] = {
                "session_id": journaled_id, "state": "journaled", "error": None,
            }
        return data


class GateWorker:
    """Gate startup and child reap independently of the public API."""

    model_sha256 = "a" * 64
    model_profile = {
        "engine": "openvino", "device": "cpu", "input_size": 640, "tracker": "motion",
    }

    def __init__(self, weights_path):
        self.weights_path = weights_path
        self.identity = None
        self.requests = []
        self.start_entered = Event()
        self.start_allowed = Event()
        self.start_allowed.set()
        self.close_entered = Event()
        self.close_allowed = Event()
        self.close_allowed.set()

    def start(self, identity):
        self.identity = identity
        self.start_entered.set()
        if not self.start_allowed.wait(5):
            raise TimeoutError("Test did not release guest worker startup")
        return {
            "runtime": {
                "device": "cpu",
                "execution_provider": "OpenVINOCPU",
                "runtime_backend": "openvino",
                "requested_device": "cpu",
                "fallback_reason": None,
            }
        }

    def process(self, request):
        self.requests.append(request)
        return {
            "frame": {
                "frame_id": request["sequence"],
                "session_id": request["session_id"],
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "objects": [],
                "image_jpeg_base64": request["image_jpeg_base64"],
            },
            "reattached": False,
        }

    def close(self, _reason):
        self.close_entered.set()
        if not self.close_allowed.wait(5):
            raise TimeoutError("Test did not release guest worker close")
        return {"completed": True, "returncode": 0, "error_code": None}


class RemoteCaptureApiTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory())
        self.root = Path(temporary) / "recordings"
        self.camera = FakeCamera()
        self.analysis = FakeAnalysis()
        self.persistence = JournaledPersistence()
        self.viewpoint = SimpleNamespace(id=uuid4(), name="Guest viewpoint", is_enabled=True)
        self.session_factory = Mock(side_effect=lambda: CameraLookup(self.viewpoint))
        self.worker = GateWorker(Path(temporary) / "synthetic.onnx")
        self.clock = 100.0

    @contextmanager
    def client(self, *, enable_remote=True):
        app = create_app(
            supervisor=self.camera, analysis_supervisor=self.analysis,
            database_probe=lambda: {"status": "ok"},
            relay_probe=lambda: {"status": "ok", "detail": "Fixture relay", "stream_ready": True},
            persistence=self.persistence, session_factory=self.session_factory,
            enable_remote=enable_remote, remote_root=self.root,
            remote_worker_factory=lambda: self.worker, remote_clock=lambda: self.clock,
        )
        with TestClient(app, base_url="http://127.0.0.1:8000",
                        client=("127.0.0.1", 50000)) as client:
            try:
                yield client
            finally:
                self.worker.start_allowed.set()
                self.worker.close_allowed.set()
                self.persistence.journal_ready.set()

    def success(self, response):
        self.assertIn(response.status_code, (200, 201, 202))
        return response.json()

    def invite(self, client):
        return self.success(client.post(INVITES, json={
            "camera_id": str(self.viewpoint.id), "confirm_viewpoint": True,
        }))

    def redeem(self, client, invite):
        access = self.success(client.post(REMOTE + "/redeem", json={"token": invite["token"]}))
        self.assertEqual(access["camera_name"], self.viewpoint.name)
        return {"Authorization": "Bearer " + access["access_token"]}

    def start(self, client, bearer, request_id=None):
        return self.success(client.post(REMOTE + "/start", headers=bearer, json={
            "request_id": request_id or str(uuid4()),
        }))["run"]

    def wait_for_state(self, client, bearer, run_id, *states):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            run = self.success(client.get(RUNS + run_id, headers=bearer))["run"]
            if run["state"] in states:
                return run
        self.fail(f"Expected {states}; last remote state was {run['state']}")

    def wait_for_owner_state(self, client, run_id, *states):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            status = self.success(client.get(INVITES))
            runs = [status.get("active_run"), *status.get("recent_runs", [])]
            for run in runs:
                if run is not None and run["id"] == run_id and run["state"] in states:
                    return run
        self.fail(f"Expected owner to see {states} for the remote run")

    def assert_host_stopped(self):
        self.assertFalse(self.camera.desired)
        self.assertNotIn("start", self.camera.calls)
        self.assertNotIn("restart", self.camera.calls)
        self.assertNotIn("start", self.analysis.calls)

    def test_remote_routes_are_opt_in(self):
        with self.client(enable_remote=False) as client:
            self.assertEqual(client.get(INVITES).status_code, 404)
            self.assertEqual(client.post(REMOTE + "/redeem", json={"token": "missing"}).status_code, 404)
            self.assert_host_stopped()

    def test_unassigned_invite_lists_without_keys_and_redeems_only_once(self):
        with self.client() as client:
            denied = client.post(INVITES, json={}, headers={"Origin": "https://external.example"})
            self.assertEqual(denied.status_code, 403)
            created = client.post(INVITES, json={})
            self.assertEqual(created.status_code, 201)
            self.assertIn("no-store", created.headers["Cache-Control"])
            invite = created.json()
            listed = self.success(client.get(INVITES))["invites"]
            self.assertEqual(listed, [{
                "invite_id": invite["invite_id"], "camera_id": None,
                "expires_at": invite["expires_at"], "state": "available",
            }])

            redeem_path = REMOTE + "/redeem"
            body = {"token": invite["token"]}
            redeemed = client.post(redeem_path, json=body)
            access = self.success(redeemed)
            self.assertIn("no-store", redeemed.headers["Cache-Control"])
            self.assertIsNone(access["camera_name"])
            self.assertTrue(access["access_token"])
            self.assertFalse(access["access_token"] == invite["token"])
            replay = client.post(redeem_path, json=body)
            self.assertEqual(replay.status_code, 401)
            self.assertEqual(replay.json()["detail"]["code"], "invalid_invite")
            listed = self.success(client.get(INVITES))["invites"]
            self.assertEqual(listed, [{
                "invite_id": invite["invite_id"], "camera_id": None,
                "expires_at": invite["expires_at"], "state": "redeemed",
            }])
            self.session_factory.assert_not_called()

    def test_unassigned_capture_analyzes_and_downloads_video_without_registry_or_traffic_writes(self):
        _, _, video = self.video_fixture()
        with self.client() as client:
            invite = self.success(client.post(INVITES, json={}))
            access = self.success(client.post(REMOTE + "/redeem", json={"token": invite["token"]}))
            bearer = {"Authorization": "Bearer " + access["access_token"]}
            run = self.start(client, bearer)
            run_id = run["id"]
            self.wait_for_state(client, bearer, run_id, "recording")
            self.assertEqual(self.worker.identity["session_id"], run["session_id"])
            self.assertEqual(self.worker.identity["capture_origin"], "browser_video")
            self.submit_frame(client, bearer, run_id, expected_persisted_frames=0)
            uploaded = self.success(self.upload(client, bearer, run_id, 1, video))["run"]
            self.assertEqual((uploaded["chunks_saved"], uploaded["bytes_saved"]), (1, len(video)))
            self.success(client.post(RUNS + run_id + "/stop", headers=bearer, json={
                "final_sequence": 1, "complete": True,
            }))
            final = self.wait_for_state(client, bearer, run_id, "stopped")
            self.assertEqual(final["recording_status"], "complete")
            self.assertEqual(final["frames_analysed"], 1)
            self.assertTrue(self.worker.close_entered.is_set())
            self.assertIsNone(self.persistence.close_session)
            self.assertEqual(self.persistence.browser_camera_ids, [])
            self.session_factory.assert_not_called()
            self.assert_host_stopped()

            owner = self.wait_for_owner_state(client, run_id, "stopped")
            self.assertTrue(owner["download_available"])
            download = client.get("/api/remote-admin/runs/" + run_id + "/recording")
            self.assertEqual(download.status_code, 200)
            self.assertEqual(download.content, video)

    def test_worker_failure_preserves_recording_and_last_frame_replay(self):
        _, _, video = self.video_fixture()
        midpoint = len(video) // 2
        with self.client() as client:
            invitation = self.success(client.post(INVITES, json={}))
            access = self.success(client.post(REMOTE + "/redeem", json={"token": invitation["token"]}))
            bearer = {"Authorization": "Bearer " + access["access_token"]}
            run_id = self.start(client, bearer)["id"]
            run_path = RUNS + run_id
            active = self.wait_for_state(client, bearer, run_id, "recording")
            self.assertEqual(active["analysis_status"], "running")
            self.assertEqual(active["study_status"], "not_assigned")
            frame_path = run_path + "/frame"
            first_frame = self.frame_payload(jpeg())
            first = self.success(client.post(frame_path, headers=bearer, json=first_frame))
            self.assertEqual(first["run"]["frames_analysed"], 1)
            self.success(self.upload(client, bearer, run_id, 1, video[:midpoint]))

            self.worker.process = Mock(side_effect=OSError("Synthetic worker stopped"))
            second_frame = self.frame_payload(jpeg(), sequence=2)
            for _ in range(2):
                failure = client.post(frame_path, headers=bearer, json=second_frame)
                self.assertEqual(failure.status_code, 409)
                self.assertEqual(failure.json()["detail"]["code"], "analysis_unavailable")
            self.worker.process.assert_called_once()

            replay = self.success(client.post(frame_path, headers=bearer, json=first_frame))
            self.assertEqual(replay["frame"], first["frame"])
            conflict = client.post(frame_path, headers=bearer, json={
                **first_frame, "browser_media_time": 0.375,
            })
            self.assertEqual(conflict.status_code, 409)
            self.assertEqual(conflict.json()["detail"]["code"], "sequence_conflict")
            leased = self.success(client.post(run_path + "/lease", headers=bearer, json={}))["run"]
            self.assertEqual(leased["state"], "recording")
            self.assertIsNone(leased["reason"])
            self.assertEqual(leased["analysis_status"], "failed")
            self.assertEqual(leased["analysis_reason"], "analysis_worker_failed")
            self.assertEqual(leased["study_status"], "not_assigned")
            self.assertEqual(leased["frames_analysed"], 1)

            self.success(self.upload(client, bearer, run_id, 2, video[midpoint:]))
            self.success(client.post(run_path + "/stop", headers=bearer, json={
                "final_sequence": 2, "complete": True,
            }))
            final = self.wait_for_state(client, bearer, run_id, "stopped")
            self.assertEqual(final["recording_status"], "complete")
            self.assertEqual(final["analysis_status"], "failed")
            self.assertEqual(final["analysis_reason"], "analysis_worker_failed")
            self.assertEqual(final["study_status"], "not_assigned")
            self.assertEqual(final["frames_analysed"], 1)
            self.assertIsNone(self.persistence.close_session)
            self.assertEqual(self.persistence.frames, [])
            self.session_factory.assert_not_called()
            self.assert_host_stopped()
            download = client.get("/api/remote-admin/runs/" + run_id + "/recording")
            self.assertEqual(download.status_code, 200)
            self.assertEqual(download.content, video)

    def test_assigned_study_write_failure_preserves_live_analysis_and_complete_video(self):
        _, _, video = self.video_fixture()
        with self.client() as client:
            bearer = self.redeem(client, self.invite(client))
            run = self.start(client, bearer)
            run_id = run["id"]
            run_path = RUNS + run_id
            active = self.wait_for_state(client, bearer, run_id, "recording")
            self.assertEqual(active["study_status"], "active")
            self.submit_frame(client, bearer, run_id)

            self.persistence.submit_frame = Mock(return_value=False)
            for sequence in (2, 3):
                response = self.success(client.post(run_path + "/frame", headers=bearer,
                                                    json=self.frame_payload(jpeg(), sequence=sequence)))
                self.assertEqual(response["frame"]["frame_id"], sequence)
                view = response["run"]
                self.assertEqual(view["state"], "recording")
                self.assertEqual(view["analysis_status"], "running")
                self.assertEqual(view["frames_analysed"], sequence)
                self.assertEqual(view["study_status"], "failed")
                self.assertEqual(view["study_reason"], "study_frame_persistence_failed")
            self.assertEqual(len(self.persistence.frames), 1)
            self.persistence.submit_frame.assert_called_once()
            self.assertEqual(self.persistence.submit_frame.call_args.args[0]["frame_id"], 2)

            self.success(self.upload(client, bearer, run_id, 1, video))
            self.success(client.post(run_path + "/stop", headers=bearer, json={
                "final_sequence": 1, "complete": True,
            }))
            final = self.wait_for_state(client, bearer, run_id, "stopped")
            self.assertEqual(self.persistence.close_session, run["session_id"])
            self.assertEqual(final["recording_status"], "complete")
            self.assertEqual(final["analysis_status"], "stopped")
            self.assertEqual(final["frames_analysed"], 3)
            self.assertEqual(final["study_status"], "failed")
            self.assertEqual(final["study_reason"], "study_frame_persistence_failed")
            self.assert_host_stopped()
            download = client.get("/api/remote-admin/runs/" + run_id + "/recording")
            self.assertEqual(download.status_code, 200)
            self.assertEqual(download.content, video)

    def test_guest_requires_enabled_viewpoint_confirmation_and_owns_only_its_run(self):
        with self.client() as client:
            invite_body = {"camera_id": str(self.viewpoint.id), "confirm_viewpoint": True}
            self.assertEqual(client.post(INVITES, json=invite_body,
                                         headers={"Origin": "https://external.example"}).status_code, 403)
            self.assertIn(client.post(INVITES, json={
                **invite_body, "confirm_viewpoint": False,
            }).status_code, (400, 403, 409, 422))
            self.viewpoint.is_enabled = False
            self.assertIn(client.post(INVITES, json=invite_body).status_code, (404, 409, 422))
            self.viewpoint.is_enabled = True

            invite = self.invite(client)
            bearer = self.redeem(client, invite)
            self.assertIn(client.post(REMOTE + "/redeem", json={
                "token": invite["token"],
            }).status_code, (400, 401, 403, 404, 409, 410))
            self.assertIn(client.post(REMOTE + "/start", json={
                "request_id": str(uuid4()),
            }).status_code, (401, 403))
            other_bearer = self.redeem(client, self.invite(client))
            run = self.start(client, bearer)
            run_id = run["id"]
            self.wait_for_state(client, bearer, run_id, "recording")
            self.assertEqual(self.persistence.browser_camera_ids, [self.viewpoint.id])
            self.assert_host_stopped()

            for method, suffix, body in (
                ("GET", "", None),
                ("POST", "/stop", {"final_sequence": 0, "complete": False}),
            ):
                with self.subTest(method=method):
                    response = client.request(method, RUNS + run_id + suffix,
                                              headers=other_bearer, json=body)
                    self.assertIn(response.status_code, (401, 403, 404))
            self.assertEqual(self.success(client.get(RUNS + run_id, headers=bearer))["run"]["state"],
                             "recording")

    def test_guest_reserves_shared_slot_until_child_reap_and_exact_session_journal(self):
        self.worker.start_allowed.clear()
        self.worker.close_allowed.clear()
        self.persistence.journal_ready.clear()
        with self.client() as client:
            self.assertFalse(self.success(client.get("/api/system/status"))["remote_capture_active"])
            bearer = self.redeem(client, self.invite(client))
            request_id = str(uuid4())
            run = self.start(client, bearer, request_id)
            run_id = run["id"]

            self.assertTrue(self.worker.start_entered.wait(5))
            self.assertTrue(self.success(client.get("/api/system/status"))["remote_capture_active"])
            self.assertEqual(self.start(client, bearer, request_id)["id"], run_id)
            self.assertEqual(client.post("/api/camera/start", json={}).status_code, 409)
            self.assert_host_stopped()
            self.worker.start_allowed.set()
            self.wait_for_state(client, bearer, run_id, "recording")
            self.submit_frame(client, bearer, run_id)
            self.success(client.post(RUNS + run_id + "/stop", headers=bearer, json={
                "final_sequence": 0, "complete": False,
            }))
            self.assertTrue(self.worker.close_entered.wait(5))
            self.assertEqual(client.post("/api/camera/restart", json={}).status_code, 409)
            self.assert_host_stopped()
            self.worker.close_allowed.set()
            self.assertTrue(self.persistence.close_received.wait(5))
            self.assertTrue(self.success(client.get("/api/system/status"))["remote_capture_active"])
            self.assertEqual(self.persistence.close_session,
                             self.success(client.get(RUNS + run_id, headers=bearer))["run"]["session_id"])
            self.assertEqual(client.post("/api/camera/start", json={}).status_code, 409)
            self.assert_host_stopped()
            self.persistence.journal_ready.set()
            self.wait_for_state(client, bearer, run_id, "stopped")
            self.assertFalse(self.success(client.get("/api/system/status"))["remote_capture_active"])
            self.assertEqual(client.post("/api/camera/start", json={}).status_code, 200)

    def test_complete_recording_downloads_before_worker_close_and_exact_session_journal(self):
        _, _, video = self.video_fixture()
        self.worker.close_allowed.clear()
        self.persistence.journal_ready.clear()
        with self.client() as client:
            bearer = self.redeem(client, self.invite(client))
            run = self.start(client, bearer)
            run_id = run["id"]
            run_path = RUNS + run_id
            download_path = "/api/remote-admin/runs/" + run_id + "/recording"
            self.wait_for_state(client, bearer, run_id, "recording")
            self.success(self.upload(client, bearer, run_id, 1, video))
            self.assertEqual(client.get(download_path).status_code, 404)
            self.success(client.post(run_path + "/stop", headers=bearer, json={
                "final_sequence": 1, "complete": True,
            }))
            self.assertTrue(self.worker.close_entered.wait(5))
            for blocked_by in ("worker", "journal"):
                if blocked_by == "journal":
                    self.worker.close_allowed.set()
                    self.assertTrue(self.persistence.close_received.wait(5))
                    self.assertEqual(self.persistence.close_session, run["session_id"])
                    close = self.persistence.snapshot()["session_close"]
                    self.assertNotEqual(close["session_id"], run["session_id"])
                with self.subTest(blocked_by=blocked_by):
                    active = self.success(client.get(INVITES))["active_run"]
                    self.assertEqual(active["id"], run_id)
                    self.assertEqual(active["state"], "stopping")
                    self.assertEqual(active["study_status"], "closing")
                    self.assertEqual(active["recording_status"], "complete")
                    self.assertIs(active["download_available"], True)
                    guest_view = self.success(client.get(run_path, headers=bearer))["run"]
                    self.assertEqual(guest_view["recording_status"], "complete")
                    download = client.get(download_path)
                    self.assertEqual(download.status_code, 200)
                    self.assertEqual(download.content, video)
                    self.assertEqual(client.post("/api/camera/start", json={}).status_code, 409)
                    self.assert_host_stopped()

            self.persistence.journal_ready.set()
            final = self.wait_for_state(client, bearer, run_id, "stopped")
            self.assertEqual(final["study_status"], "journaled")
            self.assertEqual(final["recording_status"], "complete")
            owner = self.success(client.get(INVITES))
            self.assertIsNone(owner["active_run"])
            previous = next(entry for entry in owner["recent_runs"] if entry["id"] == run_id)
            self.assertIs(previous["download_available"], True)
            self.assertEqual(client.get(download_path).content, video)
            self.assert_host_stopped()

    def test_stop_during_startup_reaps_worker_without_binding_persistence(self):
        self.worker.start_allowed.clear()
        self.worker.close_allowed.clear()
        with self.client() as client:
            bearer = self.redeem(client, self.invite(client))
            run_id = self.start(client, bearer)["id"]
            self.assertTrue(self.worker.start_entered.wait(5))
            stopped = self.success(client.post(RUNS + run_id + "/stop", headers=bearer, json={
                "final_sequence": 0, "complete": False,
            }))["run"]
            self.assertEqual(stopped["state"], "stopping")
            self.assertEqual(client.post("/api/camera/start", json={}).status_code, 409)
            self.worker.start_allowed.set()
            self.assertTrue(self.worker.close_entered.wait(5))
            self.assertEqual(self.persistence.browser_camera_ids, [])
            self.assertIsNone(self.persistence.close_session)
            self.assertEqual(client.post("/api/camera/start", json={}).status_code, 409)
            self.assert_host_stopped()
            self.worker.close_allowed.set()
            self.wait_for_state(client, bearer, run_id, "stopped")
            self.assertEqual(client.post("/api/camera/start", json={}).status_code, 200)

    def test_host_first_blocks_guest_and_guest_can_retry_after_host_stop(self):
        with self.client() as client:
            bearer = self.redeem(client, self.invite(client))
            self.assertEqual(client.post("/api/camera/start", json={}).status_code, 200)
            request_id = str(uuid4())
            response = client.post(REMOTE + "/start", headers=bearer, json={"request_id": request_id})
            self.assertEqual(response.status_code, 409)
            self.assertEqual(self.persistence.browser_camera_ids, [])
            self.assertIsNone(self.worker.identity)
            self.assertEqual(client.post("/api/camera/stop", json={}).status_code, 200)
            run = self.start(client, bearer, request_id)
            self.assertFalse(self.camera.desired)
            self.assertIn(run["state"], ("starting", "recording"))

    def test_lease_expiry_closes_guest_and_releases_slot(self):
        with self.client() as client:
            bearer = self.redeem(client, self.invite(client))
            run = self.start(client, bearer)
            run_id = run["id"]
            self.wait_for_state(client, bearer, run_id, "recording")
            self.submit_frame(client, bearer, run_id)
            self.assert_host_stopped()
            self.clock += 31
            self.assertTrue(self.worker.close_entered.wait(5))
            self.assertTrue(self.persistence.close_received.wait(5))
            expired = self.wait_for_owner_state(client, run_id, "stopped", "failed")
            self.assertEqual(expired["frames_analysed"], 1)
            self.assertNotEqual(expired["recording_status"], "complete")
            self.assertEqual(client.post("/api/camera/start", json={}).status_code, 200)

    def test_owner_revocation_ends_active_run_and_disables_its_bearer(self):
        with self.client() as client:
            invitation = self.invite(client)
            bearer = self.redeem(client, invitation)
            run_id = self.start(client, bearer)["id"]
            self.wait_for_state(client, bearer, run_id, "recording")
            self.submit_frame(client, bearer, run_id)
            revoked = client.delete(INVITES + "/" + invitation["invite_id"])
            self.assertIn(revoked.status_code, (200, 202, 204))
            self.assertIn(client.post(RUNS + run_id + "/lease", headers=bearer,
                                      json={}).status_code, (401, 403, 404, 409, 410))
            final = self.wait_for_owner_state(client, run_id, "stopped", "failed")
            self.assertNotEqual(final["recording_status"], "complete")
            self.assert_host_stopped()
            self.assertEqual(client.post("/api/camera/start", json={}).status_code, 200)

    @staticmethod
    def frame_payload(image, *, sequence=1):
        return {
            "sequence": sequence, "browser_media_time": sequence / 4,
            "source_width": 640, "source_height": 360, "width": 32, "height": 18,
            "image_jpeg_base64": base64.b64encode(image).decode("ascii"),
        }

    def submit_frame(self, client, bearer, run_id, *, expected_persisted_frames=1):
        image = jpeg()
        response = self.success(client.post(RUNS + run_id + "/frame", headers=bearer,
                                            json=self.frame_payload(image)))
        frame = response["frame"]
        self.assertEqual(response["sequence"], 1)
        self.assertEqual(frame["sequence"], 1)
        self.assertEqual(frame["session_id"], response["run"]["session_id"])
        self.assertEqual(frame["frame_id"], 1)
        self.assertEqual(base64.b64decode(frame["image_jpeg_base64"]), image)
        self.assertEqual(self.worker.requests[-1]["input_sha256"], hashlib.sha256(image).hexdigest())
        self.assertEqual(len(self.persistence.frames), expected_persisted_frames)
        self.assertEqual(response["run"]["frames_analysed"], 1)
        self.assertEqual(response["run"]["chunks_saved"], 0)

    def upload(self, client, bearer, run_id, sequence, chunk):
        return client.post(RUNS + run_id + "/chunk", headers=bearer, json={
            "sequence": sequence, "video_base64": base64.b64encode(chunk).decode("ascii"),
        })

    def video_fixture(self):
        ffmpeg = shutil.which("ffmpeg")
        ffprobe = shutil.which("ffprobe")
        if not ffmpeg or not ffprobe:
            self.skipTest("FFmpeg and FFprobe are required for recording verification")
        video = subprocess.run([
            ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=black:s=64x36:r=5",
            "-frames:v", "5", "-an", "-c:v", "libvpx", "-f", "webm", "pipe:1",
        ], check=True, capture_output=True, timeout=10).stdout
        return ffmpeg, ffprobe, video

    def test_missing_final_chunk_keeps_a_playable_prefix_partial(self):
        _, _, video = self.video_fixture()
        with self.client() as client:
            bearer = self.redeem(client, self.invite(client))
            run_id = self.start(client, bearer)["id"]
            self.wait_for_state(client, bearer, run_id, "recording")
            self.success(self.upload(client, bearer, run_id, 1, video))
            self.success(client.post(RUNS + run_id + "/stop", headers=bearer, json={
                "final_sequence": 2, "complete": True,
            }))
            final = self.wait_for_state(client, bearer, run_id, "stopped")
            self.assertEqual(final["recording_status"], "partial")
            self.assertEqual(final["chunks_saved"], 1)
            self.assertEqual(final["bytes_saved"], len(video))
            self.assert_host_stopped()

    def test_truncated_webm_cannot_finalize_complete_even_with_matching_sequence(self):
        _, _, video = self.video_fixture()
        truncated = video[:-25]
        with self.client() as client:
            bearer = self.redeem(client, self.invite(client))
            run_id = self.start(client, bearer)["id"]
            self.wait_for_state(client, bearer, run_id, "recording")
            self.success(self.upload(client, bearer, run_id, 1, truncated))
            self.success(client.post(RUNS + run_id + "/stop", headers=bearer, json={
                "final_sequence": 1, "complete": True,
            }))
            final = self.wait_for_state(client, bearer, run_id, "stopped")
            self.assertEqual(final["recording_status"], "partial")
            self.assertEqual(final["bytes_saved"], len(truncated))

    def test_recording_is_ordered_retryable_and_decodable_independently_of_frames(self):
        ffmpeg, ffprobe, video = self.video_fixture()
        midpoint = len(video) // 2
        first, last = video[:midpoint], video[midpoint:]
        with self.client() as client:
            bearer = self.redeem(client, self.invite(client))
            run_id = self.start(client, bearer)["id"]
            self.wait_for_state(client, bearer, run_id, "recording")
            self.submit_frame(client, bearer, run_id)

            self.assertEqual(self.upload(client, bearer, run_id, 2, last).status_code, 409)
            for _ in range(2):
                response = self.success(self.upload(client, bearer, run_id, 1, first))["run"]
                self.assertEqual((response["chunks_saved"], response["bytes_saved"]), (1, len(first)))
            self.assertEqual(self.upload(client, bearer, run_id, 1, first + b"x").status_code, 409)
            response = self.success(self.upload(client, bearer, run_id, 2, last))["run"]
            self.assertEqual((response["chunks_saved"], response["bytes_saved"]), (2, len(video)))

            stop_path = RUNS + run_id + "/stop"
            stop_payload = {"final_sequence": 2, "complete": True}
            self.success(client.post(stop_path, headers=bearer, json=stop_payload))
            final = self.wait_for_state(client, bearer, run_id, "stopped")
            replayed = self.success(client.post(stop_path, headers=bearer, json=stop_payload))["run"]
            self.assertEqual(replayed, final)
            self.assertEqual(client.post(stop_path, headers=bearer, json={
                "final_sequence": 1, "complete": True,
            }).status_code, 409)
            self.assertEqual(final["recording_status"], "complete")
            self.assertEqual(final["frames_analysed"], 1)
            self.assert_host_stopped()

            download = client.get("/api/remote-admin/runs/" + run_id + "/recording")
            self.assertEqual(download.status_code, 200)
            self.assertEqual(download.content, video)
            probe = subprocess.run([
                ffprobe, "-v", "error", "-show_entries", "stream=codec_name,codec_type",
                "-of", "json", "-i", "pipe:0",
            ], input=download.content, capture_output=True, check=True, timeout=10)
            self.assertEqual(json.loads(probe.stdout)["streams"], [
                {"codec_name": "vp8", "codec_type": "video"},
            ])
            decoded = subprocess.run([
                ffmpeg, "-v", "error", "-xerror", "-f", "webm", "-i", "pipe:0",
                "-map", "0:v:0", "-f", "null", "-",
            ], input=download.content, capture_output=True, check=True, timeout=10)
            self.assertEqual(decoded.stderr, b"")


if __name__ == "__main__":
    unittest.main()
