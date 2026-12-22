"""Windows private desktop ingress, active-epoch media and field telemetry."""
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx

from traffic_api.desktop import session
from traffic_api.field_media_archive import Archive
from traffic_api.field_service import FieldService
from traffic_api.field_store import load_config


class DesktopTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = home = Path(temp.name).resolve()
        (home / "assets").mkdir()
        (home / "index.html").write_text("<html><head></head></html>")
        cameras = [dict(camera_id=f"cam0{i}", name=f"Test {i}",
                        main=f"rtsp://127.0.0.1:19404/c{i}", max_mbps=5) for i in (1, 2)]
        cameras[0]["sub"] = "rtsp://127.0.0.1:19404/sub"
        (home / "cameras.json").write_text(json.dumps(dict(cameras=cameras, reserve_gib=1)))
        self.cfg = load_config(home)
        self.service = FieldService(home, self.cfg)
        self.service.store.initialize(self.cfg)
        self.api = self.enterContext(session(home, home))
        self.client = self.enterContext(httpx.Client(base_url=f"http://127.0.0.1:{self.api.port}",
                                                      trust_env=False, headers=self.api.headers()))

    def test_stop_requires_disarmed_idle_recorder(self):
        endpoint = "/api/desktop/recorder/stop"
        bodies = {cid: self.service.snapshot(cid, wanted, True, 1024**3+15000000)
                  for cid, wanted in self.service.store.wanted().items()}
        with patch("traffic_api.desktop.subprocess.run") as run:
            bodies["cam01"]["state"] = "recording"
            self.service.store.publish(bodies)
            self.assertEqual(self.client.post(endpoint, json={}).status_code, 409)
            bodies["cam01"]["state"] = "stopped"
            bodies["cam02"]["analysis"]["pending"] = 1
            self.service.store.publish(bodies)
            self.assertEqual(self.client.post(endpoint, json={}).status_code, 409)
            bodies["cam02"]["analysis"]["pending"] = 0
            self.service.store.publish(bodies)
            with patch("traffic_api.hsr_schedule.armed", return_value=True):
                self.assertEqual(self.client.post(endpoint, json={}).status_code, 409)
            with self.service.store.db() as db:
                db.execute("UPDATE controls SET until=9999999999")
            self.assertEqual(self.client.post(endpoint, json={}).status_code, 409)
            run.assert_not_called()
            with self.service.store.db() as db:
                db.execute("UPDATE controls SET until=0")
            with patch("traffic_api.desktop.subprocess.CREATE_NO_WINDOW", 0, create=True):
                self.assertEqual(self.client.post(endpoint, json={}).status_code, 200)
            self.assertEqual(run.call_args.args[0][1], "stop")
            self.assertEqual(run.call_args.args[0][-1], str(self.home))

    def test_private_owner(self):
        url = "/?workspace=wall"
        self.assertIn("al-ain-local-operations", self.client.get(url).text)
        self.assertEqual(self.client.get("/api/desktop/ready").json()["protocol"], 1)
        for path in (url, "/api/field", "/assets/view.js"):
            for headers in ({"X-AlAin-Desktop": ""}, {"X-AlAin-Desktop": "bad"},
                            {"Origin": "https://example.com"}, {"Host": "localhost"},
                            {"Sec-Fetch-Site": "cross-site"}):
                self.assertEqual(self.client.get(path, headers=headers).status_code, 404)
        for path in ("/guest", "/api/camera/start", "/docs", "/api/remote/redeem"):
            self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(self.client.post("/api/field/control", content='{}').status_code, 415)

    def test_only_current_sealed_clips_and_no_path_disclosure(self):
        directory = self.service.archive / "cam01"
        directory.mkdir(parents=True)
        with Archive(directory, None, None) as index:
            path = index.begin() / "segment-000000000.mp4"
            path.write_bytes(b"test0000")
            stamp, digest = "2026-01-15T18:00:00+00:00", sha256(path.read_bytes()).hexdigest()
            with index.db:
                index.db.execute("INSERT INTO segments VALUES (?,?,?,?,?,?,?)",
                                 (index.epoch, 0, 2, stamp, digest, 8, path.stat().st_mtime_ns))
            self.service.store.add(self.cfg.cameras[0], dict(
                epoch=index.epoch, sequence=0, path=path, sha256=digest, started_at=stamp, duration_seconds=2))
        bodies = {cid: self.service.snapshot(cid, wanted, True, 1024**3+15000000)
                  for cid, wanted in self.service.store.wanted().items()}
        bodies["cam01"].update(state="recording", epoch=index.epoch)
        self.service.store.publish(bodies)
        data = self.client.get("/api/field").json()
        self.assertNotIn("rtsp://", json.dumps(data))
        self.assertNotIn("segment-000", json.dumps(data))
        one, two = data["cameras"]
        self.assertEqual(one["latest_clip"], dict(id=1, started=stamp, seconds=2))
        self.assertEqual(one["archive_remaining_seconds"], 10)
        self.assertTrue(one["preview_configured"])
        self.assertFalse(two["preview_configured"])
        focus = "/api/field/cam01/focus/1"
        response = self.client.get(focus, headers={"Range": "bytes=0-3"})
        self.assertEqual((response.status_code, response.content), (206, b"test"))
        self.assertEqual(response.headers["cache-control"], "no-store")
        for bad in (focus.replace("01", "02"), focus + "1", focus + "9"*25):
            self.assertEqual(self.client.get(bad).status_code, 404)
        bodies["cam01"]["state"] = "stopped"
        self.service.store.publish(bodies)
        self.assertEqual(self.client.get(focus).status_code, 404)
        bodies["cam01"]["state"] = "recording"
        self.service.store.publish(bodies)
        path.write_bytes(b"changed")
        self.assertEqual(self.client.get(focus).status_code, 404)
