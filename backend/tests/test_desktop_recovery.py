"""Local-only workstation recovery fixtures. No production database or video is used."""
from contextlib import closing
from datetime import date
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from traffic_api import desktop_import, desktop_recovery as recovery
from traffic_api.desktop_access import DesktopAccess
from traffic_api.field_media_archive import Archive
from traffic_api.field_store import FieldConfig, FieldStore, binding, camera_identity, load_config
from traffic_api.field_service import FieldService
from traffic_api.hsr_atc import import_atc
from traffic_api.hsr_project import template
from traffic_api.study_recorder import _lock


class DesktopRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.data = self.root / "private data"
        self.home = self.data / "field"
        self.desktop = self.data / "desktop"
        self.snapshot = self.root / "offline backup"
        self.target = self.root / "recovery test"
        self.account = DesktopAccess(self.desktop, self.home)

    def segment(self, root, cfg, content=b"fixture video"):
        directory = cfg.archive_root(root) / "cam01"
        directory.mkdir(parents=True, exist_ok=True)
        with Archive(directory, "ffprobe", lambda _: None, identity=camera_identity(cfg.cameras[0])) as writer:
            folder = writer.begin(str(uuid4()))
            (folder / "segment-000000000.mp4.part").write_bytes(content)
            with patch("traffic_api.field_media_archive._probe", return_value=(2.0, False, 0.0)):
                writer._accept(0, 0, False)
            writer.finish("stopped")
        return folder / "segment-000000000.mp4"

    def field(self):
        self.home.mkdir()
        cfg = FieldConfig(archive=str(self.root / "external archive"),
                          cameras=[dict(camera_id="cam01", name="Fixture", main="rtsp://127.0.0.1:19555/main")])
        (self.home / "cameras.json").write_text(cfg.model_dump_json())
        service = FieldService(self.home, cfg)
        service.store.initialize(cfg)
        service.reconcile()
        path = self.segment(self.home, cfg)
        service.reconcile()
        with service.store.db() as db:
            db.execute("UPDATE controls SET enabled=1,until=9999999999")
            db.execute("INSERT INTO hsr_arm (id,token,arm) VALUES(1,'fixture','on')")
        with closing(sqlite3.connect(self.home / "reviews.sqlite3")) as db, db:
            db.execute("CREATE TABLE decisions(label TEXT)")
            db.execute("INSERT INTO decisions VALUES ('HV')")
        return path

    def draft(self):
        plan, cfg = template(date(2027, 1, 11))
        folder = self.desktop / "projects" / plan.project_id
        folder.mkdir(parents=True)
        (folder / "hsr.json").write_text(plan.model_dump_json(), encoding="utf-8")
        (folder / "cameras.json").write_text(cfg.model_dump_json(), encoding="utf-8")
        (folder / "tube-header.csv").write_text("link_id,start_local,direction,vehicle_class,count\n")
        import_atc(folder / "surveys" / plan.project_id / "tubes",
                   b"link_id,start_local,direction,vehicle_class,count\nL,2027-01-11 06:00,forward,A,10\n")
        return folder

    def imported(self, commissioned):
        folder = self.desktop / "imports" / str(uuid4())
        folder.mkdir(parents=True)
        cfg = desktop_import._config(folder.name, list(desktop_import.DEFAULT_LINE), 19690)
        (folder / "cameras.json").write_text(cfg.model_dump_json())
        path = self.segment(folder, cfg)
        source = b"source with audio" if commissioned else path.read_bytes()
        if commissioned:
            (folder / "source.mp4").write_bytes(source)
            service = FieldService(folder, cfg)
            service.store.initialize(cfg)
            service.reconcile()
        meta = dict(id=folder.name, line=desktop_import.DEFAULT_LINE, name="test.mp4",
                    sha256=hashlib.sha256(source).hexdigest(), media_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                    bytes=len(source), width=640, height=360, frames=50, seconds=2, fps=25,
                    created_utc="2026-12-12T13:00:00Z")
        (folder / "import.json").write_text(json.dumps(meta))
        return folder

    def test_roundtrip_accounts_draft_review_external_media_disarmed_and_rebound(self):
        source = self.field()
        draft = self.draft()
        result = recovery.create(self.data, self.snapshot)
        self.assertEqual((result["accounts"], result["campaigns"], result["segments"]), (1, 2, 1))
        self.assertEqual(recovery.verify(self.snapshot), result)
        self.assertEqual(recovery.restore(self.snapshot, self.target), result)
        self.assertEqual(recovery.verify(self.snapshot), result)
        restored = self.target / "field"
        config = load_config(restored)
        self.assertIsNone(config.archive)
        with FieldStore(restored).db() as db:
            self.assertIsNone(db.execute("SELECT * FROM hsr_arm").fetchone())
            self.assertEqual(tuple(db.execute("SELECT enabled,until,source FROM controls").fetchone()),
                             (0, 0, binding(config.cameras[0], restored / "recordings")))
            media = Path(db.execute("SELECT path FROM segments").fetchone()[0])
            self.assertTrue(media.is_relative_to(restored))
            self.assertEqual(media.read_bytes(), source.read_bytes())
        with FieldStore(self.home).db() as db:
            self.assertEqual(db.execute("SELECT enabled FROM controls").fetchone()[0], 1)
        with recovery.field.immutable(restored / "reviews.sqlite3") as db:
            self.assertEqual(db.execute("SELECT label FROM decisions").fetchone()[0], "HV")
        with recovery.field.immutable(self.target / recovery.REGISTRY) as db:
            self.assertEqual(db.execute("SELECT sid FROM users").fetchone()[0], self.account.sid)
            self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], result["audit_events"])
        project = self.target / "desktop/projects" / draft.name
        self.assertFalse((project / "field.sqlite3").exists())
        self.assertEqual((draft / "tube-header.csv").read_bytes(), (project / "tube-header.csv").read_bytes())
        self.assertEqual(recovery.field.check_tubes(next(project.rglob("hsr-atc.sqlite3"))), 1)

    def test_imports_before_and_after_recorder_start_with_and_without_audio(self):
        folders = [self.imported(False), self.imported(True)]
        result = recovery.create(self.data, self.snapshot)
        self.assertEqual((result["campaigns"], result["segments"]), (2, 2))
        recovery.restore(self.snapshot, self.target)
        for folder in folders:
            path = self.target / folder.relative_to(self.data)
            self.assertEqual(desktop_import._read(path, verify=True), desktop_import._read(folder, verify=True))
            self.assertEqual((path / "field.sqlite3").is_file(), (folder / "field.sqlite3").is_file())

    def test_wal_account_history_survives_and_non_admin_is_refused(self):
        with patch.object(recovery, "windows_identity", return_value=("S-1-5-333333", "other")):
            with self.assertRaisesRegex(recovery.BackupError, "administrator"):
                recovery.create(self.data, self.snapshot)
        with closing(sqlite3.connect(self.account.path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("SELECT count(*) FROM events").fetchone()
            DesktopAccess(self.desktop, self.home)
            self.assertTrue(Path(str(self.account.path) + "-wal").exists())
            result = recovery.create(self.data, self.snapshot)
            self.assertEqual(result["audit_events"], 3)
        self.assertEqual(recovery.restore(self.snapshot, self.target), result)

    def test_held_owner_or_overlapping_directories_fail_without_publishing(self):
        self.field()
        with _lock(self.home), self.assertRaisesRegex(ValueError, "owned"):
            recovery.create(self.data, self.snapshot)
        self.assertFalse(self.snapshot.exists())
        with self.assertRaises(recovery.BackupError):
            recovery.create(self.data, self.data / "recursive")
        recovery.create(self.data, self.snapshot)
        with self.assertRaises(recovery.BackupError):
            recovery.restore(self.snapshot, self.snapshot / "nested")
        self.target.mkdir()
        sentinel = self.target / "intact"
        sentinel.write_text("sentinel")
        with self.assertRaises(recovery.BackupError):
            recovery.restore(self.snapshot, self.target)
        self.assertEqual(sentinel.read_text(), "sentinel")

    def test_corruption_unlisted_files_and_escaping_names_are_rejected(self):
        self.field()
        recovery.create(self.data, self.snapshot)
        path = self.snapshot / "arbitrary"
        path.write_bytes(b"extra")
        with self.assertRaises(recovery.BackupError):
            recovery.verify(self.snapshot)
        path.unlink()
        manifest = self.snapshot / recovery.MANIFEST
        original = manifest.read_bytes()
        data = json.loads(original)
        data["campaigns"]["../escape"] = data["campaigns"].pop("field")
        manifest.write_text(json.dumps(data))
        with self.assertRaises(recovery.BackupError):
            recovery.restore(self.snapshot, self.target)
        self.assertFalse((self.root / "escape").exists())
        manifest.write_bytes(original)
        next(self.snapshot.rglob("*.mp4")).write_bytes(b"altered")
        with self.assertRaises(recovery.BackupError):
            recovery.restore(self.snapshot, self.target)
        self.assertFalse(self.target.exists())

    def test_hardlinks_and_no_admin_registry_are_rejected(self):
        path = self.account.path
        link = self.root / "alias"
        os.link(path, link)
        with self.assertRaises(ValueError):
            recovery.create(self.data, self.snapshot)
        link.unlink()
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE users SET role='reviewer'")
        with self.assertRaises(recovery.BackupError):
            recovery.create(self.data, self.snapshot)
        self.assertFalse(self.snapshot.exists())

    def test_wrong_receipt_does_not_restore_and_account_change_interrupts_create(self):
        verify = recovery.verify

        def change_user(path):
            result = verify(path)
            DesktopAccess(self.desktop, self.home)
            return result

        with patch.object(recovery, "verify", side_effect=change_user):
            with self.assertRaisesRegex(recovery.BackupError, "changed"):
                recovery.create(self.data, self.snapshot)
        self.assertFalse(self.snapshot.exists())
        summary = recovery.create(self.data, self.snapshot)
        self.assertEqual(recovery.verify(self.snapshot, summary["manifest_sha256"]), summary)
        with self.assertRaisesRegex(recovery.BackupError, "receipt"):
            recovery.restore(self.snapshot, self.target, "0"*64)
        self.assertFalse(self.target.exists())

    def test_no_field_database_rejects_unindexed_media(self):
        path = self.draft()
        media = path / "recordings/cam01"
        media.mkdir(parents=True)
        source = media / "unindexed.mp4"
        source.write_bytes(b"do not silently skip")
        with self.assertRaisesRegex(recovery.BackupError, "uncatalogued"):
            recovery.create(self.data, self.snapshot)
        self.assertFalse(self.snapshot.exists())
        self.assertEqual(source.read_bytes(), b"do not silently skip")
