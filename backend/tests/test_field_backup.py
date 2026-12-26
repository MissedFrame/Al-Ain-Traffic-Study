"""Disposable offline account, media and recovery fixtures only."""

from contextlib import closing
from datetime import date
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from traffic_api.desktop_review import review_router
from traffic_api.field_api import field_router
from traffic_api.field_media_archive import Archive, iter_segments
from traffic_api.field_service import FieldService
from traffic_api.field_store import FieldConfig, binding, camera_identity, load_config
from traffic_api.hsr_atc import atc_rows, import_atc
from traffic_api.hsr_project import template
from traffic_api.study_recorder import _lock

spec = importlib.util.spec_from_file_location(
    "field_backup", Path(__file__).resolve().parents[2] / "scripts/field-backup.py"
)
backup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backup)


class FieldBackupTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = self.root / "sealed metadata"
        self.home.mkdir()
        self.archive = self.root / "separate disk"
        self.config = FieldConfig(
            archive=str(self.archive),
            cameras=[dict(camera_id="cam01", name="Fixture", main="rtsp://127.0.0.1:12342/source")],
        )
        (self.home / "cameras.json").write_text(self.config.model_dump_json())
        self.service = FieldService(self.home, self.config)
        self.service.store.initialize(self.config)
        self.service.reconcile()
        self.directory = self.archive / "cam01"
        with Archive(
            self.directory, "ffprobe", lambda _: None, identity=camera_identity(self.config.cameras[0])
        ) as archive:
            folder = archive.begin(str(uuid4()))
            (folder / "segment-000000000.mp4.part").write_bytes(b"untouched media")
            with patch("traffic_api.field_media_archive._probe", return_value=(2.0, False, 0.0)):
                archive._accept(0, 0, False)
            archive.finish("stopped")
        self.service.reconcile()
        self.segment = next(iter_segments(self.directory))
        self.file = Path(self.segment["path"])
        self.relative = Path("recordings") / self.file.relative_to(self.archive)
        self.snapshot = self.root / "snapshot"
        self.restored = self.root / "recovered"

    def test_turning_drafts_and_review_history_survive_restore(self):
        from traffic_api import tmc_jobs
        with tmc_jobs.database(self.home,True) as db:
            db.execute("INSERT INTO jobs(id,camera,revision,status) VALUES('test','cam01',1,'frozen')")
            db.execute("INSERT INTO history(job,revision,action) VALUES('test',1,'freeze')")
        summary = backup.create(self.home,self.snapshot)
        self.assertEqual(backup.restore(self.snapshot,self.restored),summary)
        with tmc_jobs.database(self.restored) as db:
            self.assertEqual(db.execute("SELECT action FROM history WHERE job='test'").fetchone()[0],"freeze")
            self.assertEqual(db.execute("SELECT status FROM jobs WHERE id='test'").fetchone()[0],"frozen")

    def test_external_archive_with_reviews_and_queued_segment_rebound_on_restored_copy(self):
        with closing(sqlite3.connect(self.home / "reviews.sqlite3")) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE labels(track TEXT)")
            db.execute("INSERT INTO labels VALUES('LV')")
            db.commit()
            summary = backup.create(self.home, self.snapshot)
        self.assertTrue(summary["reviews"])
        self.assertEqual(summary["sealed_segments"], 1)
        self.assertEqual(summary, backup.verify(self.snapshot))
        original = self.service.store.next_segment("cam01")
        self.assertEqual(backup.restore(self.snapshot, self.restored), summary)
        self.assertEqual(backup.verify(self.snapshot), summary)
        self.assertEqual(original, self.service.store.next_segment("cam01"))
        with closing(sqlite3.connect(self.restored / "reviews.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT track FROM labels").fetchone(), ("LV",))
        config = load_config(self.restored)
        self.assertIsNone(config.archive)
        restored = FieldService(self.restored, config)
        restored.store.initialize(config)
        restored.reconcile()
        self.assertFalse(restored.unavailable)
        dst = self.restored / self.relative
        self.assertEqual(
            (dst.stat().st_mtime_ns, dst.read_bytes()), (self.file.stat().st_mtime_ns, self.file.read_bytes())
        )
        self.assertEqual(restored.store.next_segment("cam01"), dict(original, path=str(dst)))
        with restored.store.db() as db:
            self.assertEqual(
                db.execute("SELECT source FROM controls").fetchone()[0],
                binding(config.cameras[0], restored.archive),
            )
        self.assertEqual(backup.verify(self.snapshot), summary)

    def test_restore_lists_archived_shifts_and_studio_before_starting_recorder(self):
        row = self.service.store.next_segment("cam01")
        sid = str(uuid4())
        self.service.store.finish(row, result=dict(
            camera_id="cam01", epoch=row["epoch"], sequence=0, session_id=sid,
            frames=2, session_frames=2, uvh_samples=1, session_uvh_samples=1,
            tracks=1, counts={"UNKNOWN": 1}, crossings=0, events=[],
            tracks_detail=[dict(track_id=1, study_class="UNKNOWN", reason="conflict",
                                first_frame=1, last_frame=2, supporting_views=1, crossings=0)],
        ))
        summary = backup.create(self.home, self.snapshot)
        self.assertEqual(backup.restore(self.snapshot, self.restored), summary)
        app = FastAPI()
        app.include_router(field_router(self.restored, lambda: None, lambda: None))
        app.include_router(review_router(self.restored))
        with TestClient(app) as client:
            response = client.get("/api/field")
            self.assertNotIn(b"rtsp://", response.content)
            self.assertFalse(response.json()["online"])
            entry, = response.json()["cameras"]
            self.assertEqual((entry["camera_id"], entry["name"], entry["segments"]), ("cam01", "Fixture", 1))
            self.assertTrue(entry["catalog_only"])
            self.assertFalse(entry["preview"] or entry["desired_running"] or entry["analysis"]["enabled"])
            self.assertFalse({"bytes", "gaps", "free_bytes", "restarts", "last_frame_at"}.intersection(entry))
            self.assertEqual(client.get("/api/field/cam01/preview").status_code, 404)
            self.assertEqual(client.post("/api/field/control", json=dict(action="record", camera_id="all")).status_code, 409)
            shift, = client.get("/api/field/cam01/shifts").json()["items"]
            self.assertEqual((shift["shift_id"], shift["incomplete"]), (row["shift_id"], 0))
            page = client.get("/api/field/cam01/studio", params={"shift_id": shift["shift_id"]})
            self.assertEqual(page.status_code, 200, page.text)
            self.assertEqual(page.json()["items"][0]["session_id"], sid)
        with closing(sqlite3.connect(self.restored / "field.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT updated FROM service").fetchone(), (0,))
            self.assertEqual(db.execute("SELECT enabled,until,snapshot,request_id FROM controls").fetchone(),
                             (0, 0, None, None))
        self.assertEqual(backup.verify(self.snapshot), summary)

    def test_undelivered_archive_rows_recovered_on_new_home(self):
        with self.service.store.db() as db:
            db.execute("DELETE FROM segments")
        result = backup.create(self.home, self.snapshot)
        self.assertEqual(result["pending_delivery"], 1)
        backup.restore(self.snapshot, self.restored)
        config = load_config(self.restored)
        service = FieldService(self.restored, config)
        service.store.initialize(config)
        service.reconcile()
        self.assertEqual(service.store.archive_cursor("cam01"), 1)
        self.assertEqual(service.store.next_segment("cam01")["path"], str(self.restored / self.relative))

    def test_backup_preserves_recording_reserve_and_originals_on_space_failure(self):
        from types import SimpleNamespace

        before = self.file.read_bytes()
        with patch.object(backup.shutil, "disk_usage", return_value=SimpleNamespace(free=3 * 1024**3)):
            with self.assertRaisesRegex(backup.BackupError, "10 GiB"):
                backup.create(self.home, self.snapshot)
        self.assertFalse(self.snapshot.exists())
        self.assertEqual(self.file.read_bytes(), before)

    def test_backup_during_capture_in_another_home_never_publishes(self):
        from traffic_api.field_workload import capture, WorkloadBusy

        with capture(), self.assertRaises(WorkloadBusy):
            backup.create(self.home, self.snapshot)
        self.assertFalse(self.snapshot.exists())
        self.assertEqual(self.file.read_bytes(), b"untouched media")

    def test_active_owner_or_unsealed_epoch_cannot_snapshot(self):
        for root in self.home, self.directory:
            with self.subTest(path=root), _lock(root), self.assertRaisesRegex(ValueError, "owned"):
                backup.create(self.home, self.snapshot)
            self.assertFalse(self.snapshot.exists())
        with Archive(self.directory, "ffprobe", self.fail) as db:
            db.begin(str(uuid4()))
        with self.assertRaises(backup.BackupError):
            backup.create(self.home, self.snapshot)
        self.assertFalse(self.snapshot.exists())

    def test_hsr_plan_and_inactive_tube_archives_survive_but_scheduler_is_disarmed(self):
        plan, _ = template(date(2027, 1, 11))
        (self.home / "hsr.json").write_text(plan.model_dump_json())
        with closing(sqlite3.connect(self.home / "field.sqlite3")) as db:
            db.execute("INSERT INTO hsr_arm (id,token,arm) VALUES (1,'token','armed')")
            db.commit()
        content = b"link_id,start_local,direction,vehicle_class,count\nL,2027-01-11 06:00,forward,A,10\n"
        projects = [Path("surveys") / name / "tubes" for name in (plan.project_id, "previous")]
        for folder in projects:
            import_atc(self.home / folder, content)
        summary = backup.create(self.home, self.snapshot)
        self.assertTrue(summary["hsr_plan"])
        self.assertEqual((summary["tube_databases"], summary["tube_rows"]), (2, 2))
        self.assertEqual(backup.verify(self.snapshot), summary)
        self.assertEqual(backup.restore(self.snapshot, self.restored), summary)
        self.assertEqual((self.restored / "hsr.json").read_bytes(), (self.home / "hsr.json").read_bytes())
        for folder in projects:
            self.assertEqual(list(atc_rows(self.home / folder)), list(atc_rows(self.restored / folder)))
        for root, expected in [(self.home, 1), (self.snapshot, 1), (self.restored, 0)]:
            with backup.immutable(root / "field.sqlite3") as db:
                self.assertEqual(db.execute("SELECT count(*) FROM hsr_arm").fetchone()[0], expected)
        altered = self.snapshot / projects[0] / "hsr-atc.sqlite3"
        with closing(sqlite3.connect(altered)) as db:
            db.execute("UPDATE uploads SET content=x'00'")
            db.commit()
        manifest = self.snapshot / "manifest.json"
        payload = json.loads(manifest.read_text())
        payload["files"][altered.relative_to(self.snapshot).as_posix()] = backup.digest(altered)
        manifest.write_text(json.dumps(payload))
        with self.assertRaises(backup.BackupError):
            backup.verify(self.snapshot)

    def test_legacy_line_only_backup_without_hsr_tables_or_configuration(self):
        path = self.home / "cameras.json"
        config = json.loads(path.read_text())
        for key in ("requests", "capacity_profile", "compact_prepare", "detector_backend"):
            config.pop(key, None)
        legacy = self.config.model_copy(update=dict(requests=1, capacity_profile=False, compact_prepare=False))
        for camera in config["cameras"]:
            for field in (
                "movement",
                "calibration_id",
                "clock_offset_ms",
                "sync_checked_at",
                "sync_uncertainty_ms",
            ):
                camera.pop(field, None)
        path.write_text(json.dumps(config))
        with closing(sqlite3.connect(self.home / "field.sqlite3")) as db:
            db.execute("UPDATE service SET config=?", (legacy.fingerprint,))
            db.execute("DROP TABLE IF EXISTS hsr_arm")
            db.execute("DROP TABLE IF EXISTS hsr_runs")
            db.commit()
        summary = backup.create(self.home, self.snapshot)
        self.assertFalse(summary["hsr_plan"])
        self.assertEqual(summary["tube_databases"], 0)
        self.assertEqual(backup.verify(self.snapshot), summary)
        self.assertEqual(backup.restore(self.snapshot, self.restored), summary)
        old = load_config(self.restored)
        self.assertEqual((old.requests, old.capacity_profile, old.compact_prepare), (1, False, False))
        self.assertEqual((self.restored / self.relative).read_bytes(), b"untouched media")
        self.assertFalse((self.restored / "hsr.json").exists())

    def test_explicit_single_request_archive_remains_single_after_recovery(self):
        serial = self.config.model_copy(update={"requests": 1})
        (self.home / "cameras.json").write_text(serial.model_dump_json())
        self.service.store.initialize(serial)
        summary = backup.create(self.home, self.snapshot)
        self.assertEqual(backup.restore(self.snapshot, self.restored), summary)
        self.assertEqual(load_config(self.restored).requests, 1)
        self.assertEqual((self.restored / self.relative).read_bytes(), b"untouched media")

    def test_new_tube_store_created_mid_copy_rejects_snapshot(self):
        original = backup.copy

        def race(src, dest):
            original(src, dest)
            if dest.suffix == ".mp4":
                import_atc(
                    self.home / "surveys" / "new" / "tubes",
                    b"link_id,start_local,direction,vehicle_class,count\nL,2027-01-11 06:00,forward,A,10\n",
                )

        with patch.object(backup, "copy", side_effect=race), self.assertRaises(backup.BackupError):
            backup.create(self.home, self.snapshot)
        self.assertFalse(self.snapshot.exists())

    def test_corrupt_or_incomplete_snapshot_cannot_restore(self):
        backup.create(self.home, self.snapshot)
        path = self.snapshot / self.relative
        path.write_bytes(b"modified")
        with self.assertRaises(backup.BackupError):
            backup.restore(self.snapshot, self.restored)
        self.assertFalse(self.restored.exists())
        manifest = self.snapshot / "manifest.json"
        doc = json.loads(manifest.read_text())
        doc["files"][self.relative.as_posix()] = backup.digest(path)
        manifest.write_text(json.dumps(doc))
        with self.assertRaises(backup.BackupError):
            backup.verify(self.snapshot)
        del doc["files"][self.relative.as_posix()]
        manifest.write_text(json.dumps(doc))
        path.unlink()
        with self.assertRaises(backup.BackupError):
            backup.restore(self.snapshot, self.restored)
        self.assertFalse(self.restored.exists())

    def test_wal_review_written_during_copy_rejects_snapshot(self):
        real_copy = backup.copy
        with closing(sqlite3.connect(self.home / "reviews.sqlite3")) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE labels(track TEXT)")
            db.commit()

            def race(src, dest):
                real_copy(src, dest)
                if dest.suffix == ".mp4":
                    db.execute("INSERT INTO labels VALUES('changed')")
                    db.commit()

            with patch.object(backup, "copy", side_effect=race), self.assertRaises(backup.BackupError):
                backup.create(self.home, self.snapshot)
        self.assertFalse(self.snapshot.exists())

    def test_snapshot_can_be_restored_without_original_volume(self):
        backup.create(self.home, self.snapshot)
        moved = self.root / "old tree"
        moved.mkdir()
        for path in (self.home, self.archive, moved):
            self.assertTrue(path.resolve(strict=True).is_relative_to(self.root))
        self.home.rename(moved / "metadata")
        self.archive.rename(moved / "media")
        self.assertEqual(backup.verify(self.snapshot)["sealed_segments"], 1)
        backup.restore(self.snapshot, self.restored)
        self.assertEqual((self.restored / self.relative).read_bytes(), b"untouched media")

    def test_hardlinks_and_misplaced_destinations_refused(self):
        with self.assertRaises(backup.BackupError):
            backup.create(self.home, self.home / "nested")
        with self.assertRaises(backup.BackupError):
            backup.create(self.home, self.archive / "nested")
        link = self.root / "link.mp4"
        os.link(self.file, link)
        with self.assertRaises(ValueError):
            backup.create(self.home, self.snapshot)
        link.unlink()
        backup.create(self.home, self.snapshot)
        os.link(self.snapshot / self.relative, link)
        with self.assertRaises(ValueError):
            backup.verify(self.snapshot)
        self.assertFalse(self.restored.exists())

    def test_existing_snapshot_and_restore_destinations_preserved(self):
        backup.create(self.home, self.snapshot)
        with self.assertRaises(backup.BackupError):
            backup.create(self.home, self.snapshot)
        with self.assertRaises(backup.BackupError):
            backup.restore(self.snapshot, self.home)
        self.restored.mkdir()
        with self.assertRaises(backup.BackupError):
            backup.restore(self.snapshot, self.restored)
        self.assertEqual(list(self.restored.iterdir()), [])
        self.assertEqual(self.file.read_bytes(), b"untouched media")
