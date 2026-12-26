"""A review copy must not expose camera control or share corrections with another run."""
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from test_desktop_access import registry
import test_field_export as field
from traffic_api.desktop_tests_library import TestRunRoutes, catalog
from traffic_api.field_store import load_config


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.state / "test-runs"
        self.access = registry(self.state)
        self.src = field.FieldExportTests()
        self.src.setUp()
        self.addCleanup(self.src.doCleanups)
        self.src.fixture()
        self.ids = [str(uuid4()) for _ in range(2)]
        for i, key in enumerate(self.ids):
            dst = self.root / key
            shutil.copytree(self.src.home, dst)
            config = json.loads((dst / "cameras.json").read_bytes())
            config["cameras"][0]["main"] = "rtsp://127.0.0.1:14555/sample"
            (dst / "cameras.json").write_text(json.dumps(config))
            with sqlite3.connect(dst / "field.sqlite3") as db:
                db.execute("UPDATE service SET config=?,updated=0", (load_config(dst).fingerprint,))
            db.close()
            meta = dict(id=key, name="Example", order=i, saved="2026-01-01", cameras=1, shifts=1,
                        segments=2, frames=4, tracks=1, crossings=1, unknown=1, unknown_crossings=1,
                        bytes=10, fps=None, legacy=False, hsr=False)
            (dst / "run.json").write_text(json.dumps(meta))
        app = FastAPI()
        app.add_middleware(TestRunRoutes, root=self.root, access=self.access, control=lambda: None)
        self.client = self.enterContext(TestClient(app))
        self.paths = ["/api/desktop/test-runs/" + k + "/field" for k in self.ids]

    def test_catalog_is_ordered_and_omits_incomplete_copies(self):
        (self.root / ".pending-123").mkdir()
        (self.root / str(uuid4())).mkdir()
        data = catalog(self.root)
        self.assertEqual(data["skipped"], 1)
        self.assertEqual([r.id for r in data["entries"]], self.ids)
        self.assertNotIn("rtsp", self.client.get(self.paths[0]).text)

    def test_annotations_use_the_selected_run_and_preserve_the_original(self):
        a, b = self.paths
        response = self.client.post(a + "/cam01/review", json=self.src.intent)
        self.assertEqual(response.status_code, 200, response.text)
        for base, expected in [(a, 1), (b, 0)]:
            report = self.client.get(base + "/cam01/studio", params=self.src.query)
            self.assertEqual(report.json()["reviewed"], expected)
        self.assertFalse((self.src.home / "reviews.sqlite3").exists())
        self.assertEqual(self.client.post(a + "/cam01/review", json=self.src.intent).status_code, 409)

    def test_tmc_actions_use_the_registered_archive_routes_and_local_roles(self):
        path = self.paths[0] + "/cam01/tmc/jobs/" + "b" * 64 + "/"
        for action in ("retry", "reopen"):
            self.assertEqual(self.client.post(path + action, json={}, params=self.src.query).status_code, 422)
            self.assertEqual(self.client.get(path + action, params=self.src.query).status_code, 404)
        self.assertEqual(self.client.post(path + "unregistered", json={}).status_code, 404)
        with self.access._db(write=True) as db:
            db.execute("UPDATE users SET role='viewer'")
        for action in ("retry", "reopen"):
            self.assertEqual(self.client.post(path + action, json={}, params=self.src.query).status_code, 403)

    def test_desktop_permissions_and_capture_isolation(self):
        base = self.paths[0]
        for path in ["/control", "/hsr/schedule", "/hsr/tubes", "/cam01/preview"]:
            self.assertEqual(self.client.post(base + path, json={}).status_code, 404)
        self.assertEqual(self.client.get(base + "/cam01/preview").status_code, 404)
        with self.access._db(write=True) as db:
            db.execute("UPDATE users SET role='viewer'")
        self.assertEqual(self.client.post(base + "/cam01/review", json=self.src.intent).status_code, 403)
        self.assertEqual(self.client.get(base + "/cam01/package", params=self.src.query).status_code, 403)
        self.assertEqual(self.client.get(base + "/cam01/studio", params=self.src.query).status_code, 200)
        (self.root / self.ids[0] / "run.json").write_text("{}")
        self.assertEqual(self.client.get(base).status_code, 404)
