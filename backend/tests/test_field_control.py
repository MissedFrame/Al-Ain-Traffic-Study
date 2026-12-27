"""Field-only configuration, owner boundary, archive reconciliation and fair GPU handoff."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from traffic_api.field_api import field_router, status
from traffic_api.field_service import FieldService, check_capacity, relay_config, required_bytes
from traffic_api.field_store import Command, FieldConfig, FieldStore, HEARTBEAT_LIMIT, load_config
from traffic_api.main import require_camera_control, require_local_camera_origin
from traffic_api.remote_dashboard_server import DashboardIngress


class FieldControlTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.cfg_path = self.home / "cameras.json"
        self.data = dict(
            cameras=[
                dict(
                    camera_id=f"cam0{i}",
                    name=f"North {i}",
                    main=f"rtsp://test:PRIVATE@192.168.1.{i}/video",
                    sub=f"rtsp://192.168.1.{i}/preview",
                )
                for i in (1, 2)
            ]
        )
        self.cfg_path.write_text(json.dumps(self.data))
        self.config = load_config(self.home)
        self.service = FieldService(self.home, self.config)
        self.service.archive.mkdir()
        self.store = self.service.store
        self.store.initialize(self.config)
        self.publish()
        disk = patch("traffic_api.field_service.shutil.disk_usage", return_value=SimpleNamespace(free=10**13))
        disk.start()
        self.addCleanup(disk.stop)
        app = FastAPI()
        app.include_router(field_router(self.home, require_local_camera_origin, require_camera_control))
        self.app = app
        self.client = TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 53002))
        self.addCleanup(self.client.close)
        self.epoch = str(uuid4())

    def publish(self):
        self.store.publish(
            {cid: self.service.snapshot(cid, c, True, 100) for cid, c in self.store.wanted().items()}
        )

    def command(self, action, cid="all"):
        return self.client.post("/api/field/control", json=dict(action=action, camera_id=cid))

    def segment(self, cid="cam01", seq=0):
        path = self.service.archive / cid / f"{seq}.mp4"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"test")
        segment = dict(
            path=str(path),
            epoch=self.epoch,
            sequence=seq,
            sha256=hashlib.sha256(b"test").hexdigest(),
            duration_seconds=2,
            started_at="2026-01-15T18:00:00+00:00",
        )
        self.store.add(self.service.cameras[cid], segment)
        return segment

    def test_private_addresses_unique_config_and_relay(self):
        self.assertIn("cam02/sub", relay_config(self.config)["paths"])
        self.assertEqual(relay_config(self.config)["writeQueueSize"], 2048)
        for url in [
            "rtsp://8.8.8.8/video",
            "rtsp://localhost/video",
            "file:///media",
            "rtsp://127.0.0.1:18555/p",
            "rtsp://192.168.1.2/video",
            "rtsp://192.168.1.1/preview",
            "rtsp://169.254.1.1/path",
        ]:
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.data["cameras"][0]["main"] = url
                FieldConfig.model_validate(self.data)
        self.cfg_path.write_text("invalid")
        self.assertFalse(status(self.home)["configured"])

    def test_denies_guest_browser_origins_and_unknown_commands(self):
        (self.home / "index.html").write_text("owner")
        (self.home / "assets").mkdir()
        guest = DashboardIngress(self.app, self.home, owner_port=8000, guest_port=5180)
        with TestClient(guest, base_url="http://127.0.0.1:5180", client=("127.0.0.1", 44222)) as client:
            for path in ("", "/cam01/preview", "/cam01/export"):
                self.assertNotEqual(client.get("/api/field" + path).status_code, 200)
            self.assertNotEqual(
                client.post("/api/field/control", json=dict(action="record", camera_id="all")).status_code,
                202,
            )
        self.assertEqual(
            self.client.get("/api/field", headers={"Origin": "https://example.org"}).status_code, 403
        )
        self.assertEqual(
            self.client.post(
                "/api/field/control", content=b"{}", headers={"Content-Type": "text/plain"}
            ).status_code,
            415,
        )
        self.assertEqual(self.command("record", "cam03").status_code, 404)
        self.assertEqual(self.command("remove").status_code, 422)
        self.assertFalse(any(row["until"] for row in self.store.wanted().values()))

    def test_status_and_evidence_private_stale_preview_blocked(self):
        self.segment()
        preview = self.home / "preview"
        preview.mkdir()
        (preview / "cam01.jpg").write_bytes(b"\xff\xd8jpeg\xff\xd9")
        for path in ("", "/cam01/preview", "/cam01/export"):
            response = self.client.get("/api/field" + path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            for token in (b"rtsp://", b"PRIVATE", b"192.168", b".mp4"):
                self.assertNotIn(token, response.content)
        self.store.offline()
        self.assertEqual(self.client.get("/api/field/cam01/preview").status_code, 404)
        self.assertEqual(self.command("record").status_code, 409)

    def test_fleet_preflight_no_archive_creation_or_connections(self):
        fleet = FieldConfig.model_validate(
            {
                "cameras": [
                    dict(camera_id=f"cam{i:02}", name=f"Approach {i}", main=f"rtsp://192.168.14.{i}/main")
                    for i in range(1, 23)
                ],
                "archive": str(self.home / "new-archive"),
            }
        )
        with patch("traffic_api.field_service.shutil.disk_usage", return_value=SimpleNamespace(free=1024**3)):
            free, need = check_capacity(fleet, self.home)
        self.assertEqual(free, 1024**3)
        self.assertEqual(need, 10 * 1024**3 + 2_280_960_000_000)
        self.assertFalse((self.home / "new-archive").exists())

    def test_twenty_two_camera_boundary_for_configuration_and_controls(self):
        def camera(i):
            return dict(camera_id=f"cam{i:02}", name=f"Approach {i}", main=f"rtsp://192.168.14.{i}/main")

        fleet = [camera(i) for i in range(1, 23)]
        self.assertEqual(len(FieldConfig(cameras=fleet).cameras), 22)
        for item in fleet:
            Command(camera_id=item["camera_id"], action="record")
        for invalid in (fleet + [camera(23)], [camera(23)], [camera(0)], fleet[:-1] + [camera(11)]):
            with self.assertRaises(ValueError):
                FieldConfig(cameras=invalid)
        with self.assertRaises(ValueError):
            Command(camera_id="cam23", action="record")

    def test_worker_loading_is_informational_and_startup_failure_is_reported(self):
        self.segment()
        self.assertEqual(self.command("analyze").status_code, 202)
        scheduler = self.service.scheduler
        seen = []

        def observe():
            self.publish()
            cameras = self.client.get("/api/field").json()["cameras"]
            seen.append([c["analysis"] for c in cameras])

        def fail_startup(*args):
            observe()
            raise RuntimeError("simulated worker startup failure")

        def stop_on_retry(delay):
            observe()
            scheduler.stopping.set()

        scheduler.factory = fail_startup
        with (
            patch.object(scheduler.stopping, "wait", side_effect=stop_on_retry),
            self.assertLogs(level="ERROR"),
        ):
            scheduler.run()
        loading, retry = seen
        self.assertIsNone(loading[0]["error"])
        self.assertIn("Loading", loading[0]["worker_message"])
        # Capacity scheduling assigns every enabled camera before warm-up.
        # The second camera shares the worker but has no pending work.
        self.assertIn("Loading", loading[1]["worker_message"])
        self.assertIsNone(loading[1]["error"])
        self.assertEqual(loading[1]["pending"], 0)
        self.assertIsNone(retry[0]["worker_message"])
        self.assertIn("Inference unavailable", retry[0]["error"])
        self.assertEqual(retry[0]["pending"], 1)

    def test_failed_worker_released_and_next_attempt_keeps_segment(self):
        self.segment()
        self.command("analyze")
        scheduler = self.service.scheduler
        first = Mock()
        first.predict.side_effect = RuntimeError("simulated process crash")
        second = Mock()
        session = str(uuid4())
        second.predict.return_value = dict(
            camera_id="cam01",
            epoch=self.epoch,
            sequence=0,
            frames=2,
            session_frames=2,
            uvh_samples=1,
            session_id=session,
            counts={"LV": 1},
            profile=scheduler.profile,
            checkpoint=dict(
                version=1, camera="cam01", epoch=self.epoch, seq=0, session=session,
                frame_id=2, counts={"LV": 1}, motion=[],
            ),
            tracks=1,
            crossings=None,
            events=[],
            tracks_detail=[],
        )
        scheduler.factory = Mock(side_effect=[first, second])

        def wait(delay):
            if delay == 10:
                self.assertEqual(self.store.analysis("cam01")["pending"], 1)
            else:
                scheduler.stopping.set()

        with patch.object(scheduler.stopping, "wait", side_effect=wait), self.assertLogs(level="ERROR"):
            scheduler.run()
        first.close.assert_called_once()
        second.close.assert_called_once()
        self.assertEqual(scheduler.factory.call_count, 2)
        self.assertEqual(self.store.analysis("cam01")["pending"], 0)
        self.assertEqual(self.store.analysis("cam01")["frames"], 2)

    def test_control_idempotency_expiry_and_retention_budget(self):
        for hours in (24, 72):
            config = self.config.model_copy(update={"shift_hours": float(hours)})
            self.store.initialize(config)
            self.publish()
            start = time.time()
            for t in (start, start + 3):
                with patch("traffic_api.field_store.time.time", return_value=t):
                    self.store.control(config, Command(action="record_analyze", camera_id="all"))
            controls = self.store.wanted()
            self.assertEqual(controls["cam01"]["until"], start + 3600 * hours)
            self.assertAlmostEqual(
                required_bytes(config, controls, start), 10 * 1024**3 + 2 * 1_200_000 * 3600 * hours
            )
            self.assertEqual(required_bytes(config, controls, start + 3600 * hours), 10 * 1024**3)
            with patch("traffic_api.field_store.time.time", return_value=start + 3600 * hours):
                with self.assertRaises(RuntimeError):
                    self.store.control(config, Command(action="record", camera_id="all"))

    def test_stop_accepts_heartbeat_published_while_waiting_for_writer(self):
        self.assertEqual(self.command("record_analyze").status_code, 202)
        entering = Event()
        original_db = FieldStore.db

        @contextmanager
        def traced(store, **kwargs):
            with original_db(store, **kwargs) as db:
                db.set_trace_callback(lambda sql: entering.set() if sql == "BEGIN IMMEDIATE" else None)
                yield db

        # A real second writer and a controlled clock make the previous failure
        # deterministic without relying on relative thread speeds or sleep().
        with ThreadPoolExecutor(1) as pool, patch.object(FieldStore, "db", traced), patch(
            "traffic_api.field_store.time"
        ) as clock:
            clock.time.return_value = 1000.0
            with original_db(self.store) as writer:
                writer.execute("BEGIN IMMEDIATE")
                pending = pool.submit(self.command, "stop")
                self.assertTrue(entering.wait(3))
                self.assertFalse(pending.done())
                clock.time.return_value = 1000.25
                writer.execute("UPDATE service SET updated=1000.25 WHERE id=1")
            reply = pending.result(timeout=5)
        self.assertEqual(reply.status_code, 202, reply.text)
        for target in self.store.wanted().values():
            self.assertEqual(target["until"], 0)
            self.assertEqual(target["enabled"], 1)
            self.assertEqual(target["request_id"], reply.json()["request_id"])

    def test_stop_keeps_strict_heartbeat_and_configuration_checks(self):
        self.assertEqual(self.command("record").status_code, 202)
        before = self.store.wanted()
        cases = [(1000 - HEARTBEAT_LIMIT, self.config.fingerprint), (1000.1, self.config.fingerprint),
                 (0, self.config.fingerprint), (1000, "different")]
        for beat, fingerprint in cases:
            with self.subTest(beat=beat), patch("traffic_api.field_store.time") as clock:
                clock.time.return_value = 1000.0
                with self.store.db() as db:
                    db.execute("UPDATE service SET updated=?,config=? WHERE id=1", (beat, fingerprint))
                self.assertEqual(self.command("stop").status_code, 409)
                self.assertEqual(self.store.wanted(), before)

    def test_offline_catalog_requires_media_binding_and_explicit_disarm(self):
        self.segment()
        self.store.initialize(self.config)
        entry, = status(self.home)["cameras"]
        self.assertEqual(entry["camera_id"], "cam01")
        self.assertTrue(entry["catalog_only"])
        self.assertNotIn("PRIVATE", json.dumps(entry))
        with self.store.db() as db:
            original = db.execute("SELECT source FROM controls WHERE camera='cam01'").fetchone()[0]
        for beat, fingerprint, source, until, enabled in (
            (1, self.config.fingerprint, original, 0, 0),
            (time.time(), self.config.fingerprint, original, 0, 0),
            (0, "other config", original, 0, 0),
            (0, self.config.fingerprint, "other camera", 0, 0),
            (0, self.config.fingerprint, original, 1, 0),
            (0, self.config.fingerprint, original, 0, 1),
        ):
            with self.subTest(updated=beat, until=until, enabled=enabled):
                with self.store.db() as db:
                    db.execute("UPDATE service SET updated=?,config=? WHERE id=1", (beat, fingerprint))
                    db.execute("UPDATE controls SET source=?,until=?,enabled=? WHERE camera='cam01'",
                               (source, until, enabled))
                snapshot = status(self.home)
                self.assertFalse(snapshot["online"])
                self.assertEqual(snapshot["cameras"], [])

    def test_pause_does_not_stop_recording_and_stop_does_not_cancel_analysis(self):
        self.assertEqual(self.command("record_analyze").status_code, 202)
        self.command("pause", "cam01")
        self.command("stop", "cam02")
        controls = self.store.wanted()
        self.assertGreater(controls["cam01"]["until"], time.time())
        self.assertFalse(controls["cam01"]["enabled"])
        self.assertEqual(controls["cam02"]["until"], 0)
        self.assertTrue(controls["cam02"]["enabled"])
        self.store.initialize(self.config)
        self.assertFalse(status(self.home)["online"])
        self.assertFalse(any(r["enabled"] or r["until"] for r in self.store.wanted().values()))

    def test_drift_idempotent_import_and_conflicting_identity(self):
        row = self.segment()
        self.store.add_many(self.config.cameras[0], [row] * 513)
        self.assertEqual(self.store.analysis("cam01")["pending"], 1)
        with self.assertRaises(ValueError):
            self.store.add(self.config.cameras[0], dict(row, sha256="0" * 64))
        self.data["cameras"][0]["line"] = [0, 0.2, 1, 0.7]
        self.cfg_path.write_text(json.dumps(self.data))
        self.assertFalse(status(self.home)["online"])
        self.assertEqual(self.command("analyze").status_code, 409)
        with self.assertRaises(ValueError):
            self.store.initialize(load_config(self.home))

    def mock_tick(self, space):
        self.service.streams = Mock()
        self.service.streams.ready.return_value = True
        self.service.streams.preview.return_value = False
        with (
            patch("traffic_api.field_service.shutil.disk_usage", return_value=SimpleNamespace(free=space)),
            patch.object(self.service.recorder, "start") as start,
        ):
            self.service.tick()
            return [c.args[0] for c in start.call_args_list]

    def test_admission_denies_group_atomically_and_stale_command_cannot_cancel(self):
        with patch("traffic_api.field_service.shutil.disk_usage", return_value=SimpleNamespace(free=1)):
            self.assertEqual(self.command("record_analyze").status_code, 409)
            self.assertTrue(
                all(not row["until"] and not row["enabled"] for row in self.store.wanted().values())
            )
            self.assertEqual(self.command("analyze", "cam02").status_code, 202)
        first = self.command("record").json()["request_id"]
        old = self.store.wanted()["cam01"]["shift_id"]
        self.command("stop")
        next_id = self.command("record").json()["request_id"]
        self.assertNotEqual(first, next_id)
        self.assertFalse(self.store.deny("cam01", "late", if_shift=old))
        self.assertFalse(self.store.deny("cam01", "late", if_request_id=first))
        self.assertGreater(self.store.wanted()["cam01"]["until"], time.time())

    def test_disk_checks_and_single_camera_quarantine(self):
        self.command("record")
        self.assertEqual(self.mock_tick(10), [])
        self.assertIn("Insufficient", self.store.wanted()["cam01"]["error"])
        with patch.object(self.service.recorder, "recover", side_effect=[ValueError(), None]):
            self.service.reconcile()
        self.command("record_analyze")
        self.assertEqual(self.mock_tick(10**13), ["cam02"])
        self.assertEqual(self.service.scheduler.ids, ["cam02"])
        self.assertFalse(self.store.wanted()["cam01"]["enabled"])

    def test_ordered_round_robin_retries_and_corruption(self):
        for cid in ("cam01", "cam02"):
            for i in range(2):
                self.segment(cid, i)
        self.command("analyze")
        scheduler = self.service.scheduler
        scheduler.worker = Mock()
        order = []
        controls = self.store.wanted()
        sessions = {cid: str(uuid4()) for cid in controls}
        for _ in range(4):
            row = scheduler.choose(controls)
            cid, seq = row["camera"], row["seq"]
            order.append((cid, seq))
            result = dict(
                camera_id=cid,
                epoch=self.epoch,
                sequence=seq,
                frames=50,
                session_frames=50 * (seq + 1),
                uvh_samples=7,
                tracks=1,
                counts={"LV": 1},
                crossings=None,
                tracks_detail=[],
                events=[],
                session_id=sessions[cid],
                profile=scheduler.profile,
                checkpoint=dict(
                    version=1, camera=cid, epoch=self.epoch, seq=seq, session=sessions[cid],
                    frame_id=50 * (seq + 1), counts={"LV": 1}, motion=[],
                ),
            )
            scheduler.worker.predict.return_value = dict(result, camera_id="cam10")
            with self.assertRaises(RuntimeError):
                scheduler.analyze(row)
            self.assertEqual(self.store.next_segment(cid)["seq"], seq)
            scheduler.worker.predict.return_value = result
            scheduler.analyze(row)
        self.assertEqual(order, [("cam01", 0), ("cam02", 0), ("cam01", 1), ("cam02", 1)])
        self.assertIsNone(scheduler.choose(controls))
        self.assertEqual(self.store.analysis("cam02")["uvh_samples"], 14)
        bad = self.segment(seq=2)
        Path(bad["path"]).write_bytes(b"corrupt")
        scheduler.analyze(scheduler.choose(controls))
        self.assertEqual(self.store.analysis("cam01")["failed"], 1)
        self.command("analyze", "cam01")
        self.assertEqual(self.store.analysis("cam01")["pending"], 1)
        self.assertEqual(self.store.analysis("cam02")["pending"], 0)
