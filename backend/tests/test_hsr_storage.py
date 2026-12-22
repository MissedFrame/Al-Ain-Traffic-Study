"""Exercise per-volume estimates and schedule/ZIP admission without any camera or real workspace."""

from contextlib import closing, redirect_stdout
from datetime import date, datetime
from io import BytesIO, StringIO
import json
from pathlib import Path
import runpy
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from traffic_api import hsr_storage as storage
from traffic_api.field_export import NotReady
from traffic_api.field_store import FieldStore
from traffic_api.hsr_api import survey_router
from traffic_api.hsr_project import DUBAI, load_plan, template
from traffic_api.hsr_schedule import change


GIB = 1024**3
SCRIPT = Path(__file__).resolve().parents[2] / "scripts/hsr-survey.py"


class HsrStorageTests(TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.plan, self.config = template(date(2027, 1, 11))
        self.plan.calendar_confirmed = True
        self.config.reserve_gib = 1
        self.target = self.home / "draft.zip"
        self.now = datetime(2027, 1, 12, 5, 30, tzinfo=DUBAI).timestamp()

    def report(self, **options):
        return storage.storage_report(self.home, self.plan, self.config, self.target,
                                      now=self.now, **options)

    def single(self):
        self.plan.sites = self.plan.sites[:1]
        self.config.cameras = self.config.cameras[:1]
        cam = self.config.cameras[0]
        cam.calibration_id = "F01"
        cam.sync_checked_at = "2027-01-12T05:00:00+04:00"
        cam.sync_uncertainty_ms = 5
        cam.clock_offset_ms = 0
        (self.home / "cameras.json").write_text(self.config.model_dump_json())
        (self.home / "hsr.json").write_text(self.plan.model_dump_json())
        store = FieldStore(self.home)
        store.initialize(self.config)
        with store.db() as db:
            db.execute("UPDATE service SET updated=?", (self.now,))
        app = FastAPI()
        app.include_router(survey_router(self.home, lambda: None, {"Cache-Control": "no-store"}))
        return self.enterContext(TestClient(app))

    def test_whole_campaign_on_one_volume_without_creating_folders(self):
        with patch.object(storage, "_volume", return_value=(5, 1300 * GIB)):
            report = self.report()
        self.assertEqual(report["planned_bytes"], 8 * 6 * (10800 + 180) * 10**6)
        self.assertEqual(report["recording_bytes"], 632_448_000_000)
        self.assertEqual(report["backup_video_bytes"], report["planned_bytes"])
        self.assertFalse(report["automatic_deletion"])
        self.assertIn("separate verified backup", report["retention_notice"])
        self.assertEqual(report["status"], "insufficient")
        self.assertEqual(report["recording_shortfall_bytes"], 0)
        volume, = report["volumes"]
        self.assertEqual(volume["required_bytes"], 632_448_000_000 + 2 * (527_040_000_000 + storage.ZIP_ALLOWANCE) + GIB)
        self.assertEqual(volume["shortfall_bytes"], volume["required_bytes"] - 1300 * GIB)
        self.assertFalse(list(self.home.iterdir()))

    def test_index_and_recording_fit_even_when_two_raw_zip_copies_do_not(self):
        self.config.reserve_gib = 10
        with patch.object(storage, "_volume", return_value=(1, 803_000_000_000)):
            report = self.report()
        index = report["index_delivery"]
        self.assertEqual(report["status"], "insufficient")
        self.assertEqual(index["status"], "estimated")
        self.assertFalse(index["includes_video"])
        drive, = index["volumes"]
        self.assertEqual(drive["required_bytes"], 632_448_000_000 + 42 * GIB)
        self.assertEqual(drive["shortfall_bytes"], 0)
        self.assertFalse(list(self.home.iterdir()))
        with patch.object(storage, "_volume", return_value=(1, drive["required_bytes"] - 1)):
            small = self.report()["index_delivery"]
        self.assertEqual(small["status"], "insufficient")
        self.assertEqual(small["volumes"][0]["shortfall_bytes"], 1)

    def test_index_checks_each_volume_and_never_relaxes_the_reserve(self):
        self.config.reserve_gib = 10
        with patch.object(storage, "_volume", side_effect=[(1, 34*GIB), (2, 18*GIB)]):
            storage.require_export_space(self.home, self.plan, self.config, False, self.target, index=True)
        for stages in ([(1, 34*GIB-1), (2, 18*GIB)], [(1, 34*GIB), (2, 18*GIB-1)],
                       [(1, 42*GIB-1), (1, 42*GIB-1)], [(1, 100*GIB), OSError()]):
            with self.subTest(stages=stages), patch.object(storage, "_volume", side_effect=stages):
                with self.assertRaises(NotReady):
                    storage.require_export_space(self.home, self.plan, self.config, False, self.target, index=True)
        self.assertFalse(list(self.home.iterdir()))

    def test_split_volumes_aggregate_shared_destination_and_recordings(self):
        self.config.archive = str(self.home / "external")
        self.target = self.home / "external" / "draft.zip"
        self.target.parent.mkdir()
        def volume(path):
            return (1, 900 * GIB) if path == self.target.parent else (2, 800 * GIB)
        with patch.object(storage, "_volume", side_effect=volume):
            report = self.report()
        a, b = report["volumes"]
        self.assertEqual(a["roles"], ["recording", "destination"])
        self.assertGreater(a["shortfall_bytes"], 0)
        self.assertEqual(b["roles"], ["staging"])
        self.assertEqual(b["shortfall_bytes"], 0)
        self.assertEqual(b["required_bytes"], report["staged_zip_bytes"] + GIB)

    def test_indexed_media_and_remaining_windows_have_separate_budgets(self):
        self.single()
        folder = self.home / "recordings/cam01"
        folder.mkdir(parents=True)
        with closing(sqlite3.connect(folder / "archive.sqlite3")) as db:
            db.executescript("CREATE TABLE segments(size INTEGER); INSERT INTO segments VALUES(40000000000);")
        self.now = datetime(2027, 1, 12, 23, 0, tzinfo=DUBAI).timestamp()
        report = self.report()
        self.assertEqual(report["existing_bytes"], 40_000_000_000)
        self.assertEqual(report["backup_video_bytes"], 40_000_000_000 + 3 * 10980 * 10**6)
        self.assertEqual(report["recording_bytes"], 3 * 10980 * 1200000)
        self.assertEqual(report["destination_bytes"], 40_000_000_000 + 3 * 10980 * 10**6 + storage.ZIP_ALLOWANCE)
        export = self.report(export=True)
        self.assertEqual(export["recording_bytes"], 0)
        self.assertEqual(export["staged_zip_bytes"], 40_000_000_000 + storage.ZIP_ALLOWANCE)
        self.assertEqual(self.report(export=True, media=False)["staged_zip_bytes"], storage.ZIP_ALLOWANCE)

    def test_unknown_volume_or_bad_destination_never_passes(self):
        # Absent subdirectories are allowed for project staging, not for an output file.
        self.assertEqual(storage._volume(self.home / "not-created" / "more")[0], self.home.stat().st_dev)
        self.target = self.home / "not-created" / "draft.zip"
        report = self.report(export=True)
        self.assertEqual(report["status"], "unverified")
        self.assertIsNone(report["volumes"][-1]["free_bytes"])
        self.assertNotIn(str(self.home), json.dumps(report))
        with self.assertRaises(NotReady):
            storage.require_export_space(self.home, self.plan, self.config, True, self.target)
        with patch.object(storage, "_volume", side_effect=OSError("sensitive path")):
            report = self.report()
        self.assertEqual(report["status"], "unverified")
        self.assertNotIn("sensitive", str(report))
        self.assertFalse(list(self.home.iterdir()))

    def test_recording_admission_ignores_export_only_shortfall_and_allows_disarm(self):
        self.single()
        with patch.object(storage, "_volume", return_value=(1, 20 * GIB)):
            with self.assertRaisesRegex(NotReady, "remaining HSR"):
                change(self.home, True, self.now)
        with patch.object(storage, "_volume", return_value=(1, 90 * GIB)):
            self.assertEqual(self.report()["status"], "insufficient")
            change(self.home, True, self.now)
        with patch.object(storage, "_volume", side_effect=AssertionError):
            change(self.home, False, self.now)

    def test_clock_endpoint_and_survey_storage(self):
        client = self.single()
        report = client.get("/hsr").raise_for_status().json()
        self.assertEqual(report["storage"]["planned_bytes"], 65_880_000_000)
        self.assertIn("Download location unknown", str(report["storage"]["issues"]))
        data = dict(camera_id="cam01", sync_checked_at="2027-01-12T05:20:00+04:00",
                    clock_offset_ms=-12, sync_uncertainty_ms=4, reference="Sheet-15")
        with patch("traffic_api.hsr_schedule.time.time", return_value=self.now):
            response = client.post("/hsr/clock-check", json=data)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(client.post("/hsr/clock-check", json=data).status_code, 409)
            self.assertEqual(client.post("/hsr/clock-check", json=dict(data, reference="")).status_code, 422)
        plan, _ = load_plan(self.home)
        self.assertEqual([c.model_dump() for c in plan.clock_checks], [data])

    def test_api_recording_gate_and_expired_campaign(self):
        client = self.single()
        with patch("traffic_api.hsr_storage.time.time", return_value=self.now), \
             patch("traffic_api.hsr_survey.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.fromtimestamp(self.now, DUBAI)
            with patch.object(storage, "_volume", return_value=(1, 20 * GIB)):
                report = client.get("/hsr").raise_for_status().json()
                self.assertFalse(report["schedule_ready"])
                self.assertGreater(report["storage"]["recording_shortfall_bytes"], 0)
                self.assertIn("Insufficient recording space", report["message"])
            with patch.object(storage, "_volume", return_value=(1, 90 * GIB)):
                report = client.get("/hsr").raise_for_status().json()
                self.assertTrue(report["schedule_ready"])
                self.assertEqual(report["storage"]["status"], "insufficient")
        self.now += 7 * 86400
        result = self.report()
        self.assertEqual(result["recording_bytes"], 0)
        self.assertEqual(result["planned_bytes"], 65_880_000_000)
        self.assertIn("elapsed", str(result["issues"]))

    def test_download_rechecks_exact_final_size_and_closes_on_failure(self):
        client = self.single()
        fake = BytesIO(b"actual zip")
        with patch.object(storage, "_volume", side_effect=[(1, 3*GIB), (1, 3*GIB), (1, GIB)]), \
             patch("traffic_api.hsr_survey.package", return_value=fake):
            self.assertEqual(client.get("/hsr/package").status_code, 409)
        self.assertTrue(fake.closed)

    def test_cli_explicit_destination_and_small_draft(self):
        self.single()
        args = [str(SCRIPT), "check", "--home", str(self.home), "--destination", str(self.target)]
        with patch("sys.argv", args), redirect_stdout(StringIO()) as output:
            runpy.run_path(str(SCRIPT), run_name="__main__")
        result = json.loads(output.getvalue())
        self.assertNotIn("Download location unknown", str(result["storage"]))
        self.assertFalse(self.target.exists())
        args[1] = "export"
        with patch("sys.argv", args), redirect_stdout(StringIO()):
            runpy.run_path(str(SCRIPT), run_name="__main__")
        self.assertTrue(self.target.is_file())
        self.assertGreater(self.target.stat().st_size, 0)
