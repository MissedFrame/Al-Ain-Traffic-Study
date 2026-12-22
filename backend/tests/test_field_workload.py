"""Isolated workload leases. No real recorder, process supervisor or GPU is started."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from io import BytesIO
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from unittest import TestCase
from unittest.mock import patch

from traffic_api import field_export, field_workload as workload, hsr_schedule, hsr_survey
from traffic_api.field_store import Command, FieldStore
from traffic_api.hsr_project import DUBAI, template


class FieldWorkloadTests(TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=str(self.home / "user")))

    def configure(self):
        # Keep the fixture heartbeat fixed even when SQLite flushes are slow.
        self.enterContext(patch("traffic_api.field_store.time.time", return_value=time.time()))
        self.plan, self.config = template(date(2027, 1, 11))
        self.plan.sites = self.plan.sites[:1]
        self.plan.calendar_confirmed = True
        self.config.cameras = self.config.cameras[:2]
        self.config.reserve_gib = 1
        camera = self.config.cameras[0]
        camera.calibration_id = "demo"
        camera.sync_checked_at = "2027-01-12T05:00:00+04:00"
        camera.sync_uncertainty_ms = 5
        camera.clock_offset_ms = 0
        (self.home / "cameras.json").write_text(self.config.model_dump_json())
        (self.home / "hsr.json").write_text(self.plan.model_dump_json())
        self.store = FieldStore(self.home)
        self.store.initialize(self.config)
        self.store.publish({})
        self.now = datetime(2027, 1, 12, 5, 30, tzinfo=DUBAI).timestamp()

    def command(self, action):
        return self.store.control(self.config, Command(camera_id="cam02", action=action))

    def test_two_recorders_block_bulk_work_without_changing_state(self):
        with workload.capture(), workload.capture():
            with self.assertRaises(workload.WorkloadBusy):
                hsr_survey.package(self.home, True)
            with self.assertRaises(workload.WorkloadBusy):
                field_export.package(self.home, "cam01", "trial")
            with self.assertRaises(workload.WorkloadBusy), workload.transfer():
                self.fail("Backup started during capture")
        self.assertFalse((self.home / "field.sqlite3").exists())
        self.assertFalse((self.home / "surveys").exists())

    def test_staged_download_blocks_starts_until_closed_on_another_thread(self):
        self.configure()
        initial = self.store.wanted()
        with hsr_survey.package(self.home) as download:
            self.assertEqual(download.read(2), b"PK")
            for action in ("record", "record_analyze"):
                with self.assertRaisesRegex(workload.WorkloadBusy, "before recording"):
                    self.command(action)
            self.assertEqual(initial, self.store.wanted())
            with self.assertRaises(workload.WorkloadBusy):
                hsr_survey.package(self.home)
            self.command("stop")
            self.command("pause")
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(download.close).result()
        with patch("traffic_api.field_service.ensure_capacity"):
            self.command("record")
        self.assertGreater(self.store.wanted()["cam02"]["until"], time.time())

    def test_out_of_plan_pending_camera_prevents_export(self):
        self.configure()
        with patch("traffic_api.field_service.ensure_capacity"):
            self.command("record")
        with self.assertRaises(field_export.NotReady):
            hsr_survey.package(self.home)
        self.assertFalse(hsr_survey.collect(self.home, self.plan, self.config)[0]["can_export"])

    def test_armed_schedule_and_bulk_transfer_exclude_each_other(self):
        self.configure()
        with self.store.db() as db:
            db.execute("UPDATE service SET updated=?", (self.now,))
        with patch("traffic_api.hsr_storage.require_recording_space"):
            with workload.transfer(), self.assertRaises(workload.WorkloadBusy):
                hsr_schedule.change(self.home, True, now=self.now)
            hsr_schedule.change(self.home, True, now=self.now)
        with self.assertRaisesRegex(field_export.NotReady, "Disarm"):
            hsr_survey.package(self.home)
        _, opening, _ = next(hsr_schedule.deadlines(self.plan, self.config))
        initial = self.store.wanted()
        with workload.transfer():
            with self.assertRaises(workload.WorkloadBusy):
                hsr_schedule.advance(self.store, self.config, opening)
            self.assertEqual(initial, self.store.wanted())
            hsr_schedule.change(self.home, False, now=self.now)

    def test_package_failure_unlocks_and_nested_writer_holds_until_close(self):
        with patch("traffic_api.hsr_survey.load_plan", side_effect=OSError):
            with self.assertRaises(OSError):
                hsr_survey.package(self.home)
        with workload.capture():
            pass
        writer = workload.protected_export(lambda **kw: BytesIO(b"stage"))
        outer = workload.protected_export(lambda: writer(raw_files={"clip.mp4": True}))
        with outer() as archive:
            self.assertEqual(archive.read(), b"stage")
            with self.assertRaises(workload.WorkloadBusy), workload.capture():
                self.fail("Capture started before download close")
        with workload.capture():
            pass

    def test_abrupt_process_exit_releases_shared_and_exclusive_locks(self):
        # Load only the workload implementation and dependencies in an isolated interpreter.
        root = Path(__file__).resolve().parents[2]
        code = (
            "import os,sys; sys.path[:0]=sys.argv[1:3]; "
            "from traffic_api import field_workload as w; "
            "guard=getattr(w,sys.argv[3])(); guard.__enter__(); "
            "print('ready',flush=True); sys.stdin.readline(); os._exit(7)"
        )
        for action, other in (("capture", workload.transfer), ("transfer", workload.capture)):
            with self.subTest(action=action), subprocess.Popen(
                [sys.executable, "-I", "-B", "-S", "-c", code, str(root), str(root / "backend/src"), action],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ) as child:
                try:
                    self.assertEqual(child.stdout.readline().strip(), "ready")
                    with self.assertRaises(workload.WorkloadBusy), other():
                        self.fail("Conflicting process admitted")
                finally:
                    child.communicate(input="exit", timeout=10)
                self.assertEqual(child.returncode, 7)
                with other():
                    pass
