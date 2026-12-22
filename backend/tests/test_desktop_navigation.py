"""One Windows operator, isolated per-project origins. No camera devices."""
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import httpx

from traffic_api.desktop import DesktopSession, session
from traffic_api.desktop_navigation import OperatorHost


class OperatorHostTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = root / "home"
        self.home.mkdir()
        self.state = root / "state"
        self.project = self.state / "projects" / "SURVEY-1"
        self.recording = self.state / "imports" / "d3af105c-a7cb-458f-8de8-684c45cab6a1"
        for folder in (self.project, self.recording):
            folder.mkdir(parents=True)
            (folder / "cameras.json").write_text("{}")
        self.host = OperatorHost(self.home, self.state, "field")
        self.child = SimpleNamespace(stdin=BytesIO())
        self.active = self.enterContext(ExitStack())
        self.previous = self.host._active = object()
        self.events = []
        self.active.callback(self.events.append, "original closed")

        @contextmanager
        def stand_in(target, *, state_dir, select, return_home):
            self.assertEqual(state_dir, self.state)
            self.selected = select
            self.return_home = return_home
            try:
                yield DesktopSession(12345, "f" * 64)
            finally:
                self.events.append("candidate closed")

        self.enterContext(patch("traffic_api.desktop_navigation.session", stand_in))

    def test_project_changes_only_after_acknowledgement_and_retires_old_origin(self):
        result = Future()
        self.host._replies.put(b"ready:12345")
        current = self.host._switch(self.child, self.project, self.active, result)
        self.addCleanup(current.close)
        self.assertIsNone(result.result(timeout=1))
        self.assertEqual(self.events, ["original closed"])
        self.assertNotEqual(self.host._active, self.previous)
        self.assertEqual(json.loads(self.child.stdin.getvalue()),
                         dict(port=12345, workspace="projects", project="SURVEY-1", token="f" * 64))
        with self.assertRaises(RuntimeError):
            self.host._request(self.previous, self.project)
        with patch.object(self.host, "_request") as request:
            self.return_home()
            request.assert_called_once_with(self.host._active, self.home)

    def test_reject_mismatched_or_failed_ack_without_touching_active_workspace(self):
        for reply in (b"failed:12345", b"ready:12346", None):
            with self.subTest(reply=reply):
                self.host._replies.put(reply)
                result = Future()
                current = self.host._switch(self.child, self.recording, self.active, result)
                self.assertIs(current, self.active)
                self.assertIs(self.host._active, self.previous)
                with self.assertRaises(RuntimeError):
                    result.result(timeout=1)
        self.assertEqual(self.events, ["candidate closed"] * 3)

    def test_destinations_and_exclusion(self):
        self.assertEqual(self.host._destination(self.recording), ("review", "Import d3af105c"))
        self.assertEqual(self.host._destination(self.home), ("field", None))
        for target in (self.state.parent / "elsewhere", self.project.parent / "missing",
                       self.project / "child"):
            with self.assertRaises(ValueError):
                self.host._destination(target)
        with self.host._gate, self.assertRaises(RuntimeError):
            self.host._request(self.previous, self.recording)

    def test_opening_workspace_exposes_no_return_callback(self):
        self.host._prepare(self.active, self.home)
        self.assertIsNone(self.return_home)

    def test_home_endpoint_rejects_untrusted_requests_and_never_accepts_a_path(self):
        (self.home / "assets").mkdir()
        (self.home / "index.html").write_text("<html><head></head></html>")
        callback = Mock()
        route = "/api/desktop/workspace/home"
        with session(self.home, self.home, state_dir=self.state, return_home=callback) as api:
            with httpx.Client(base_url=f"http://127.0.0.1:{api.port}", headers=api.headers(), trust_env=False) as client:
                self.assertIn("al-ain-return-home", client.get("/?workspace=wall").text)
                self.assertEqual(client.post(route, json={}, headers={"X-AlAin-Desktop": ""}).status_code, 404)
                self.assertEqual(client.post(route, content=b"bad").status_code, 415)
                callback.assert_not_called()
                response = client.post(route, json={"path": "ignored"})
                self.assertEqual(response.json(), {"opened": "home"})
                callback.assert_called_once_with()
        with session(self.home, self.home, state_dir=self.state) as api:
            with httpx.Client(base_url=f"http://127.0.0.1:{api.port}", headers=api.headers(), trust_env=False) as client:
                self.assertNotIn("al-ain-return-home", client.get("/?workspace=wall").text)
                self.assertEqual(client.post(route, json={}).status_code, 409)
