"""Restart with the actual study-binding guard and fake capture components."""
from pathlib import Path
import threading
import unittest
from unittest.mock import patch
from uuid import UUID

from fastapi.testclient import TestClient
import test_api as fixtures
from study_classification.handoff import AssessmentHandoff
from traffic_api.analysis import AnalysisSupervisor
from traffic_api.main import create_app
from traffic_api.settings import settings


class BoundAnalysis(fixtures.FakeAnalysis):
    bind_study_camera=AnalysisSupervisor.bind_study_camera
    _require_capture_admission_locked=AnalysisSupervisor._require_capture_admission_locked
    _retry_close_locked=AnalysisSupervisor._retry_close_locked
    _close_snapshot_locked=AnalysisSupervisor._close_snapshot_locked

    def __init__(self):
        super().__init__()
        self._action_lock=threading.RLock();self._lock=threading.RLock()
        self._process=None;self._study_requested=True;self._study_bundle=Path('fixture.json')
        self._unaccepted_close=None;self._session_close_status=None
        self._study_handoff=AssessmentHandoff(lambda value:True)
        self._study_context_consumer=lambda **context:True
        self._study_status={}
        self.requested_device='cpu';self.requested_engine='openvino';self.tracker='motion';self.input_size=640

    @property
    def _desired_running(self):
        return self.desired


class RegisteredPersistence(fixtures.FakePersistence):
    def prepare_capture(self):
        super().prepare_capture()
        return UUID('11111111-1111-4111-8111-111111111111')


class AssessmentRestartTests(unittest.TestCase):
    def test_enabled_running_analysis_and_camera_can_restart_after_safe_rebind(self):
        for route in ('/api/analysis/restart','/api/camera/restart'):
            with self.subTest(route=route):
                camera=fixtures.FakeCamera();camera.desired=True;camera.state='streaming'
                analysis=BoundAnalysis();analysis.desired=True
                persistence=RegisteredPersistence()
                app=create_app(supervisor=camera,analysis_supervisor=analysis,persistence=persistence,
                    database_probe=lambda:{'status':'ok'},relay_probe=lambda:{'status':'ok'})
                with patch.object(settings,'study_classification_enabled',True),TestClient(app,client=('127.0.0.1',12345)) as client:
                    response=client.post(route,json={})
                    self.assertEqual(response.status_code,200,response.text)
                    self.assertTrue(analysis.desired)
                    self.assertEqual(analysis._study_camera_id,'11111111-1111-4111-8111-111111111111')
                    self.assertIn('stop',analysis.calls)
                    self.assertTrue(analysis._study_active)
