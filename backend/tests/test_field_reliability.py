"""Isolated archive and supervisor failures. No GPU, real camera, network or dashboard."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
from io import StringIO
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from traffic_api.field_media_archive import iter_gaps
from traffic_api.field_recovery import list_gaps
from traffic_api.field_service import FieldService
from traffic_api.field_store import Command, FieldConfig


class ReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.camera = dict(
            camera_id="cam01",
            name="Approach",
            main="rtsp://user:demo@192.168.7.4/main",
            line=[0.1, 0.2, 0.8, 0.2],
        )
        self.config = FieldConfig(cameras=[self.camera], reserve_gib=1, shift_hours=0.01)
        self.service = self.setup_site(self.home, self.config)
        self.store = self.service.store
        self.store.busy_timeout = 0.05
        self.service.tick()

    def setup_site(self, home, config):
        home.mkdir(exist_ok=True)
        (home / "cameras.json").write_text(config.model_dump_json(), encoding="utf-8")
        service = FieldService(home, config)
        service.pool = self.enterContext(ThreadPoolExecutor(max_workers=1))
        self.addCleanup(service.recorder.close)
        service.recorder._command = lambda _: [
            sys.executable,
            "-I",
            "-S",
            "-c",
            'import sys;print("frame=1",flush=True);sys.stdin.readline()',
        ]
        service.streams = Mock()
        service.streams.ready.return_value = True
        service.streams.preview.return_value = False
        service.scheduler.status = lambda _: dict(processing=False, worker_error=None)
        service.store.initialize(config)
        service.reconcile()
        return service

    def command(self, action):
        return self.store.control(self.config, Command(action=action, camera_id="cam01"))

    def capture(self, intervals, *, lost=False):
        camera = self.service.recorder
        source = camera._sources["cam01"]
        notify = camera.on_segment

        def delivery(cid, segment):
            if lost and segment["sequence"] == 1:
                raise sqlite3.OperationalError("lost callback")
            notify(cid, segment)

        self.shift = str(uuid4())
        with (
            patch.object(camera, "on_segment", delivery),
            camera._archive(source, self.service.archive / "cam01") as archive,
        ):
            folder = archive.begin(self.shift)
            for i, (offset, broken) in enumerate(intervals):
                (folder / f"segment-{i:09d}.mp4.part").write_bytes(b"fixture" + bytes([i]))
                with patch("traffic_api.field_media_archive._probe", return_value=(5.0, broken, 0.0)):
                    archive._accept(i, offset, False)
            archive.finish("stopped")
            source.stats(archive)

    def test_segment_commit_during_status_collection_is_delivered_before_publication(self):
        from traffic_api.field_api import status

        initial = self.service._catch_up

        def raced_commit(cid):
            initial(cid)
            if not self.service.recorder.snapshot(cid)["segments"]:
                self.capture([(0, False)])

        with patch.object(self.service, "_catch_up", side_effect=raced_commit) as deliver:
            self.service._tick()
        self.assertEqual(deliver.call_count, 2)
        row = status(self.home)["cameras"][0]
        self.assertEqual(self.store.archive_cursor("cam01"), 1)
        self.assertEqual(row["catalog_pending_segments"], 0)
        self.assertFalse(row["catalog_delivery_failed"])
        self.assertFalse(row["error"])
        self.assertLessEqual(row["sampled_at"], row["published_at"])

    def test_live_reconciliation_survives_missed_callback_and_failed_catalog_insert(self):
        from traffic_api.field_api import status

        self.capture([(0, False), (5, False), (10, False)], lost=True)
        self.assertEqual(self.service.recorder.snapshot("cam01")["callback_errors"], 1)
        self.assertIsNone(self.store.next_segment("cam01"))
        with patch.object(self.store, "add_many", side_effect=sqlite3.OperationalError("locked")):
            self.service.tick()
        self.assertEqual(self.store.archive_cursor("cam01"), 0)
        row = status(self.home)["cameras"][0]
        self.assertEqual(row["catalog_pending_segments"], 3)
        self.assertTrue(row["catalog_delivery_failed"])
        self.assertIn("Catalog delivery pending", row["error"])
        self.service.tick()
        self.service.tick()
        rows = [json.loads(row) for row in self.store.evidence("cam01")]
        self.assertEqual([r["seq"] for r in rows], [0, 1, 2])
        self.assertEqual({r["shift_id"] for r in rows}, {self.shift})
        self.assertEqual(self.store.archive_cursor("cam01"), 3)

    def test_time_gap_and_pts_error_reach_ordered_handoff(self):
        self.capture([(0, False), (13, False), (18, True)])
        rows = list(self.service.recorder.iter_segments("cam01", after=1))
        self.assertEqual(
            [(r["discontinuity"], r["source_pts_discontinuity"]) for r in rows], [(True, False), (True, True)]
        )
        self.service.tick()
        rows = [json.loads(row) for row in self.store.evidence("cam01")]
        self.assertEqual([bool(r["discontinuity"]) for r in rows], [False, True, True])
        self.assertEqual([r["source_pts_discontinuity"] for r in rows], [False, False, True])
        gaps = list(iter_gaps(self.service.archive / "cam01"))
        self.assertEqual([r["reason"] for r in gaps], ["timeline_discontinuity", "source_pts_discontinuity"])

    def test_busy_control_writer_never_closes_recorder(self):
        self.command("record")
        self.service.tick()
        before = self.service.recorder.snapshot("cam01")
        self.assertTrue(before["desired_running"])
        with self.store.db() as conflict, redirect_stderr(StringIO()):
            conflict.execute("BEGIN IMMEDIATE")
            self.service.tick()
            self.assertTrue(self.service._degraded)
            self.assertTrue(self.service.recorder.snapshot("cam01")["desired_running"])
        self.service.tick()
        self.assertFalse(self.service._degraded)
        self.command("stop")
        self.service.tick()
        self.service.stops["cam01"].result(timeout=8)
        self.assertEqual(self.service.recorder.snapshot("cam01")["state"], "stopped")

    def test_monotonic_deadline_survives_backward_clock_and_relay_restart(self):
        control = dict(shift_id="shift", until=1030)
        deadline = self.service._deadline("cam01", control, 1000, 300)
        self.assertEqual(deadline, 330)
        self.assertEqual(self.service._deadline("cam01", control, 940, 320), 330)
        self.assertLessEqual(self.service._deadline("cam01", control, 950, 333), 333)
        self.assertEqual(self.service._deadline("cam01", dict(control, shift_id="fresh"), 1000, 333), 363)

    def test_relay_outage_preserves_shift_and_emits_gap(self):
        self.command("record")
        self.service.tick()
        shift = self.store.wanted()["cam01"]["shift_id"]
        deadline = time.monotonic() + 5
        while self.service.recorder.snapshot("cam01")["state"] != "recording":
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        self.service.streams.ready.return_value = False
        self.service.tick()
        self.service.stops["cam01"].result(timeout=8)
        self.assertEqual(self.store.wanted()["cam01"]["shift_id"], shift)
        (gap,) = iter_gaps(self.service.archive / "cam01")
        self.assertEqual((gap["shift_id"], gap["reason"]), (shift, "relay_unavailable"))
        self.service.streams.ready.return_value = True
        self.service.tick()
        self.assertIn("cam01", self.service.active)
        self.assertEqual(self.store.wanted()["cam01"]["shift_id"], shift)

    def test_disk_denial_is_atomic_and_preserves_prior_analysis_setting(self):
        self.assertFalse(self.store.wanted()["cam01"]["enabled"])
        for previous in (0, 1):
            if previous:
                self.command("analyze")
            with patch("traffic_api.field_service.shutil.disk_usage") as usage:
                usage.return_value.free = 100
                with self.assertRaisesRegex(ValueError, "Insufficient"):
                    self.command("record_analyze")
            row = self.store.wanted()["cam01"]
            self.assertEqual((row["until"], row["enabled"]), (0, previous))

    def test_changed_home_cannot_relabel_archive_and_password_rotation_is_allowed(self):
        self.capture([(0, False)])
        self.service.tick()
        archive = str(self.service.archive)
        for i, change in enumerate((dict(main="rtsp://192.168.7.6/main"), dict(line=[0.1, 0.2, 0.4, 0.8]))):
            config = FieldConfig(cameras=[dict(self.camera, **change)], archive=archive)
            changed = self.setup_site(self.home / f"other{i}", config)
            self.assertEqual(changed.unavailable, {"cam01"})
            self.assertIsNone(changed.store.next_segment("cam01"))
        current = dict(self.camera, main="rtsp://user:rotated@192.168.7.4/main")
        updated = self.setup_site(self.home, FieldConfig(cameras=[current]))
        self.assertFalse(updated.unavailable)
        self.assertEqual(updated.store.archive_cursor("cam01"), 1)

    def test_unbound_legacy_media_requires_matching_prior_receipt(self):
        self.capture([(0, False)])
        self.service.tick()
        db = sqlite3.connect(self.service.archive / "cam01/archive.sqlite3")
        try:
            with db:
                db.execute("DROP TABLE archive_identity")
                db.execute("ALTER TABLE epochs DROP COLUMN shift_id")
        finally:
            db.close()
        changed = self.setup_site(
            self.home / "foreign", FieldConfig(cameras=[self.camera], archive=str(self.service.archive))
        )
        self.assertEqual(changed.unavailable, {"cam01"})
        original = self.setup_site(self.home, self.config)
        self.assertFalse(original.unavailable)
        self.assertEqual(original.store.archive_cursor("cam01"), 1)

    def test_off_shift_stop_during_reconnect_excludes_idle_interval(self):
        source = self.service.recorder._sources["cam01"]

        def capture(src, archive):
            folder = archive.begin(src.shift_id)
            (folder / "segment-000000000.mp4.part").write_bytes(b"data")
            archive._accept(0, 0, False)
            if reason == "stopped":
                src.stop.set()
            return reason

        def stop_during_backoff(_):
            source.stop.set()
            return True

        with (
            patch.object(self.service.recorder, "_capture", side_effect=capture),
            patch.object(source.stop, "wait", side_effect=stop_during_backoff),
            patch("traffic_api.field_media_archive._probe", return_value=(5, False, 0)),
            patch(
                "traffic_api.field_media_archive.utc", side_effect=lambda: f"2026-12-18T{hour}:00:00+00:00"
            ),
        ):
            for hour, reason in (("01", "disconnected"), ("13", "stopped")):
                source.stop.clear()
                self.service.recorder._run(source)
        self.assertEqual(len(list(self.service.recorder.iter_segments("cam01"))), 2)
        self.assertEqual(list_gaps(self.home, "cam01"), [])
