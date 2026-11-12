"""API safety tests use a fake supervisor and never invoke a capture executable."""
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from traffic_api.main import create_app
from traffic_api.settings import Settings


class FakeCamera:
    def __init__(self):
        self.desired = False
        self.state = "stopped"
        self.calls = []

    def open(self):
        self.calls.append("open")

    def snapshot(self):
        return {
            "desired_running": self.desired, "state": self.state if self.desired else "stopped",
            "name": "Fake camera", "width": 1280, "height": 720, "fps": 30,
            "pid": None, "restart_count": 0, "last_frame_at": None,
            "last_error": None, "next_retry_at": None,
        }

    def start(self):
        self.calls.append("start")
        self.desired = True
        self.state = "starting"
        return self.snapshot()

    def stop(self):
        self.calls.append("stop")
        self.desired = False
        self.state = "stopped"
        return self.snapshot()

    def restart(self):
        self.calls.append("restart")
        self.desired = True
        self.state = "starting"
        return self.snapshot()

    def close(self):
        self.calls.append("close")
        self.desired = False


class FakeAnalysis:
    def __init__(self):
        self.desired = False
        self.calls = []
        self.frame = None

    def open(self):
        self.calls.append("open")

    def snapshot(self):
        return {"desired_running": self.desired,
                "state": "waiting" if self.desired else "stopped",
                "pid": None,
                "session_id": self.frame.get("session_id") if self.desired and self.frame else None,
                "last_frame_at": None,
                "last_error": None, "restart_count": 0, "frames_processed": 0,
                "inference_ms": None, "inference_fps": None, "frame_age_ms": None,
                "model": "YOLOv8n", "tracker": "OpenTrafficCam IoU", "device": "unknown",
                "requested_device": "cpu", "requested_engine": "onnxruntime", "runtime_backend": None,
                "execution_provider": None, "fallback_reason": None}

    def start(self):
        self.calls.append("start")
        self.desired = True
        return self.snapshot()

    def stop(self):
        self.calls.append("stop")
        self.desired = False
        self.frame = None
        return self.snapshot()

    def restart(self):
        self.calls.append("restart")
        self.desired = True
        self.frame = None
        return self.snapshot()

    def close(self):
        self.calls.append("close")
        self.desired = False
        self.frame = None

    def latest(self, after_session=None, after_frame_id=None):
        frame = self.frame if self.desired else None
        unchanged = bool(
            frame is not None
            and after_session == frame.get("session_id")
            and after_frame_id == frame.get("frame_id")
        )
        return {
            "status": self.snapshot(),
            "frame": None if unchanged else frame,
            "unchanged": unchanged,
        }

class FakePersistence:
    def __init__(self):
        self.calls = []
        self.error = None
    def open(self): self.calls.append('open')
    def close(self): self.calls.append('close')
    def prepare_capture(self):
        self.calls.append('prepare')
        if self.error: raise self.error
    def submit_frame(self, frame): self.calls.append('frame')
    def end_session(self, session_id, reason): self.calls.append('end')
    def snapshot(self): return {'status':'ok','pending':0,'error':None}


class CameraApiTests(unittest.TestCase):
    def setUp(self):
        self.camera = FakeCamera()
        self.analysis = FakeAnalysis()
        self.db = lambda: {"status": "ok", "detail": "Fake database"}
        self.relay = lambda: {"status": "ok", "detail": "Fake relay", "stream_ready": True}
        self.persistence = FakePersistence()
        self.app = create_app(self.camera, self.db, self.relay, self.analysis, persistence=self.persistence)

    def client(self, **kwargs):
        return TestClient(self.app, client=("127.0.0.1", 50000), **kwargs)

    def test_saved_tracking_requires_registration_before_capture_can_start(self):
        from traffic_api.tracking import CaptureRegistrationError
        self.persistence.error = CaptureRegistrationError('Register a camera')
        with self.client() as client:
            response = client.post('/api/camera/start', json={})
            self.assertEqual(response.status_code, 409)
            self.assertFalse(self.camera.desired)
            self.assertFalse(self.analysis.desired)
            self.assertEqual(self.persistence.calls, ['open','prepare'])
        self.assertEqual(self.persistence.calls[-1], 'close')

    def test_startup_polling_and_shutdown_never_start_camera(self):
        with self.client() as client:
            for _ in range(3):
                response = client.get("/api/system/status")
                self.assertEqual(response.status_code, 200)
                self.assertFalse(response.json()["camera"]["desired_running"])
                self.assertFalse(response.json()["stream"]["ready"])
                self.assertEqual(response.headers["cache-control"], "no-store")
            self.assertEqual(self.camera.calls, ["open"])
        self.assertEqual(self.camera.calls, ["open", "close"])

    def test_actions_only_on_explicit_json_post(self):
        with self.client() as client:
            self.assertEqual(client.get("/api/camera/start").status_code, 405)
            self.assertEqual(client.post("/api/camera/start").status_code, 415)
            self.assertEqual(self.camera.calls, ["open"])
            response = client.post("/api/camera/start", json={})
            self.assertTrue(response.json()["desired_running"])
            response = client.post("/api/camera/stop", json={})
            self.assertFalse(response.json()["desired_running"])
            for _ in range(2):
                self.assertFalse(client.get("/api/system/status").json()["camera"]["desired_running"])
            self.assertEqual(self.camera.calls, ["open", "start", "stop"])

    def test_untrusted_browser_origin_cannot_start(self):
        with self.client() as client:
            response = client.post("/api/camera/start", json={}, headers={"Origin": "https://untrusted.example"})
            self.assertEqual(response.status_code, 403)
            self.assertEqual(self.camera.calls, ["open"])
            self.assertEqual(client.post("/api/camera/start", json={}, headers={"Origin": "http://127.0.0.1:5173"}).status_code, 200)

    def test_nonlocal_client_cannot_control(self):
        with TestClient(self.app, client=("192.0.2.1", 50000)) as client:
            self.assertEqual(client.post("/api/camera/start", json={}).status_code, 403)
            self.assertEqual(self.camera.calls, ["open"])

    def test_degraded_dependencies_are_reported_separately(self):
        app = create_app(self.camera,
            lambda: {"status": "error", "detail": "Database unavailable"},
            lambda: {"status": "error", "detail": "Relay unavailable", "stream_ready": False}, self.analysis)
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            data = client.get("/api/system/status").json()
            self.assertEqual(data["api"]["status"], "ok")
            self.assertEqual(data["database"]["status"], "error")
            self.assertEqual(data["relay"]["status"], "error")
            self.assertEqual(data["camera"]["state"], "stopped")
            self.assertEqual(client.get("/health/database").status_code, 503)
            self.assertEqual(client.get("/health").status_code, 200)

    def test_analysis_polling_is_idle_and_explicit_start_stop_controls_both(self):
        with self.client() as client:
            for _ in range(3):
                self.assertFalse(client.get("/api/system/status").json()["analysis"]["desired_running"])
                self.assertIsNone(client.get("/api/analysis/latest").json()["frame"])
            self.assertEqual(self.analysis.calls, ["open"])
            client.post("/api/camera/start", json={})
            self.assertEqual(self.analysis.calls, ["open", "start"])
            self.analysis.frame = {"frame_id": 1, "image_jpeg_base64": "fake"}
            self.assertIsNotNone(client.get("/api/analysis/latest").json()["frame"])
            client.post("/api/camera/stop", json={})
            self.assertFalse(self.analysis.desired)
            self.assertIsNone(client.get("/api/analysis/latest").json()["frame"])
            self.assertFalse(client.get("/api/system/status").json()["camera"]["desired_running"])
            self.assertEqual(self.analysis.calls, ["open", "start", "stop"])
        self.assertEqual(self.analysis.calls[-1], "close")

    def test_analysis_only_restart_requires_live_camera_and_preserves_capture(self):
        with self.client() as client:
            denied = client.post("/api/analysis/restart", json={})
            self.assertEqual(denied.status_code, 409)
            self.assertEqual(self.camera.calls, ["open"])
            self.assertEqual(self.analysis.calls, ["open"])

            self.camera.desired = True
            self.camera.state = "streaming"
            restarted = client.post("/api/analysis/restart", json={})
            self.assertEqual(restarted.status_code, 200)
            self.assertEqual(restarted.json()["state"], "waiting")
            self.assertEqual(self.camera.calls, ["open"])
            # The old session must stop before prepare_capture can rebind its
            # persistence context. Camera capture remains streaming throughout.
            self.assertEqual(self.analysis.calls, ["open", "stop", "restart"])

    def test_latest_frame_cursor_is_paired_and_returns_unchanged_without_payload(self):
        frame = {
            "frame_id": 12,
            "session_id": "session-a",
            "image_jpeg_base64": "large-frame-payload",
        }
        self.analysis.desired = True
        self.analysis.frame = frame
        with self.client() as client:
            unchanged = client.get("/api/analysis/latest", params={
                "after_session": "session-a", "after_frame_id": 12,
            })
            self.assertEqual(unchanged.status_code, 200)
            self.assertTrue(unchanged.json()["unchanged"])
            self.assertIsNone(unchanged.json()["frame"])
            self.assertEqual(unchanged.json()["status"]["session_id"], "session-a")

            changed = client.get("/api/analysis/latest", params={
                "after_session": "session-a", "after_frame_id": 11,
            })
            self.assertEqual(changed.status_code, 200)
            self.assertFalse(changed.json()["unchanged"])
            self.assertEqual(changed.json()["frame"], frame)

            self.assertEqual(client.get("/api/analysis/latest", params={"after_frame_id": 12}).status_code, 422)
            self.assertEqual(client.get("/api/analysis/latest", params={"after_session": ""}).status_code, 422)
            self.assertEqual(client.get("/api/analysis/latest", params={"after_session": "session-a", "after_frame_id": -1}).status_code, 422)

    def test_restart_clears_analysis_and_stops_it_before_restarting_camera(self):
        order = []
        original_stop = self.analysis.stop
        original_restart = self.camera.restart
        original_start = self.analysis.start
        def stop_analysis():
            order.append("analysis stop")
            return original_stop()
        def restart_camera():
            order.append("camera restart")
            return original_restart()
        def start_analysis():
            order.append("analysis start")
            return original_start()
        self.analysis.stop = stop_analysis
        self.camera.restart = restart_camera
        self.analysis.start = start_analysis
        with self.client() as client:
            client.post("/api/camera/restart", json={})
            self.assertEqual(order, ["analysis stop", "camera restart", "analysis start"])
    def test_loopback_media_settings_reject_external_capture_target(self):
        with self.assertRaises(ValueError):
            Settings(database_url="postgresql://unused", camera_publish_url="rtsp://example.com/feed", _env_file=None)

    def test_inference_request_settings_validate_environment_and_supported_pipeline(self):
        import os
        defaults = Settings(database_url='postgresql://unused', _env_file=None)
        self.assertEqual(defaults.analysis_inference_requests, 1)
        self.assertFalse(defaults.study_classification_enabled)
        with patch.dict(os.environ, {'ANALYSIS_INFERENCE_REQUESTS':'3'}):
            config = Settings(database_url='postgresql://unused', analysis_engine='openvino', _env_file=None)
        self.assertEqual(config.analysis_inference_requests, 3)
        enabled_study = Settings(database_url='postgresql://unused', analysis_engine='openvino',
                                 analysis_inference_requests=3, study_classification_enabled=True, _env_file=None)
        self.assertTrue(enabled_study.study_classification_enabled)
        for changes in (
                {'analysis_inference_requests':0}, {'analysis_inference_requests':2},
                {'analysis_inference_requests':4}, {'analysis_inference_requests':True},
                {'analysis_inference_requests':3.0}, {'analysis_inference_requests':'invalid'},
                {'analysis_engine':'onnxruntime'}, {'analysis_device':'cuda'},
                {'analysis_input_size':1280}, {'analysis_detection_profile':'accuracy'}, {'analysis_tracker':'iou'}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                Settings(**{'database_url':'postgresql://unused', '_env_file':None,
                            'analysis_engine':'openvino', 'analysis_inference_requests':3, **changes})

    def test_create_app_forwards_opt_in_inference_requests(self):
        config = Settings(database_url='postgresql://unused', analysis_engine='openvino',
                          analysis_inference_requests=3, _env_file=None)
        with patch('traffic_api.main.settings', config), patch(
                'traffic_api.main.AnalysisSupervisor', return_value=self.analysis) as factory:
            create_app(self.camera, self.db, self.relay, persistence=self.persistence)
        self.assertEqual(factory.call_args.kwargs['inference_requests'], 3)

    def test_analysis_device_settings_are_explicit_and_default_to_cpu(self):
        defaults = Settings(database_url="postgresql://unused", _env_file=None)
        self.assertEqual(defaults.analysis_engine, "onnxruntime")
        self.assertEqual(defaults.analysis_opencv_threads, 1)
        self.assertFalse(defaults.analysis_pipelined_output)
        self.assertEqual(defaults.analysis_device, "cpu")
        self.assertFalse(defaults.analysis_allow_cpu_fallback)
        cuda = Settings(database_url="postgresql://unused", analysis_device="cuda",
                         analysis_allow_cpu_fallback=True, _env_file=None)
        self.assertEqual(cuda.analysis_device, "cuda")
        self.assertTrue(cuda.analysis_allow_cpu_fallback)
        with self.assertRaises(ValueError):
            Settings(database_url="postgresql://unused", analysis_device="auto", _env_file=None)
        openvino = Settings(database_url="postgresql://unused", analysis_engine="openvino", _env_file=None)
        self.assertEqual(openvino.analysis_engine, "openvino")
        pipelined = Settings(database_url="postgresql://unused", analysis_opencv_threads=4,
                             analysis_pipelined_output=True, _env_file=None)
        self.assertEqual(pipelined.analysis_opencv_threads, 4)
        self.assertTrue(pipelined.analysis_pipelined_output)
        with self.assertRaises(ValueError):
            Settings(database_url="postgresql://unused", analysis_engine="openvino", analysis_device="cuda", _env_file=None)
        with self.assertRaises(ValueError):
            Settings(database_url="postgresql://unused", analysis_opencv_threads=9, _env_file=None)


if __name__ == "__main__":
    unittest.main()

