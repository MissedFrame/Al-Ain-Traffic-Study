"""Exercise setup and project switching without any recorder or network source."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from traffic_api.desktop_projects import project_router
from traffic_api.hsr_project import load_plan
from traffic_api.hsr_survey import collect


API = "/api/desktop/projects"


class ProjectTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.library = base / "projects"
        self.current = base / "active"
        self.current.mkdir()
        self.select = Mock()
        app = FastAPI()
        app.include_router(project_router(self.current, self.library, lambda: None, self.select))
        self.client = self.enterContext(TestClient(app))
        self.draft = self.client.get(API + "/template").raise_for_status().json()
        self.draft["plan"]["project_id"] = "NEW-001"
        self.target = self.library / "NEW-001"
        for i, camera in enumerate(self.draft["settings"]["cameras"], 1):
            self.assertFalse(camera["main"])
            camera["main"] = f"rtsp://user:PRIVATE@127.0.0.1:19555/{i}"

    def test_template_checks_and_disarmed_creation(self):
        self.assertEqual(self.client.get(API).json()["entries"], [])
        response = self.client.post(API + "/validate", json=self.draft)
        self.assertEqual(response.status_code, 200, response.text)
        summary = response.json()
        self.assertEqual((summary["links"], summary["turning"], summary["weaving"]), (22, 6, 2))
        self.assertTrue(summary["full_scope"])
        self.assertTrue(summary["problems"])
        self.assertFalse(self.library.exists())
        response = self.client.post(API, json=self.draft)
        self.assertEqual(response.status_code, 201, response.text)
        # Free space is sampled again on creation, after the files have been written.
        created = response.json()
        estimate = summary.pop("storage")
        self.assertEqual(created.pop("storage")["planned_bytes"], estimate["planned_bytes"])
        self.assertEqual(created, summary)
        self.assertEqual(estimate["planned_bytes"], 527_040_000_000)
        self.assertEqual(estimate["volumes"][0]["roles"], ["recording", "staging", "destination"])
        self.assertNotIn("PRIVATE", response.text)
        self.assertFalse((self.target / "field.sqlite3").exists())
        self.assertEqual(list(self.current.iterdir()), [])
        self.assertEqual(self.select.call_count, 0)
        plan, cfg = load_plan(self.target)
        self.assertEqual(len(cfg.cameras), 8)
        data, _ = collect(self.target, plan, cfg)
        self.assertFalse(data["scheduler_enabled"])
        self.assertEqual(sum(s["expected"] for s in data["sites"]), 14784 + 576)
        self.assertTrue((self.target / "tube-header.csv").is_file())
        self.assertNotIn("PRIVATE", self.client.get(API).text)
        response = self.client.post(API + "/NEW-001/open", json={})
        self.assertEqual(response.status_code, 200, response.text)
        self.select.assert_called_once_with(self.target)

    def test_trial_camera_and_survey_metadata_are_saved_together(self):
        self.draft["plan"]["sites"][0].update(latitude=24.28, longitude=54.2, field_notes="Site log 17")
        self.draft["settings"]["cameras"][0]["scene_profile"] = "hsr_precision"
        result = self.client.post(API, json=self.draft)
        self.assertEqual(result.status_code, 201, result.text)
        plan, cfg = load_plan(self.target)
        first = plan.sites[0]
        self.assertEqual((first.latitude, first.longitude, first.field_notes), (24.28, 54.2, "Site log 17"))
        self.assertEqual(cfg.cameras[0].scene_profile, "hsr_precision")
        self.assertIsNone(cfg.cameras[1].scene_profile)

    def test_ttm_checkpoint_roundtrip_and_register_guards(self):
        a, b = self.draft["plan"]["sites"][:2]
        point = dict(reference="TMC-1", crs="survey grid", confirmation="drawing-17")
        a.update(tmc_point=point, latitude=24.28, longitude=54.2)
        b.update(tmc_point=point, latitude=24.29, longitude=54.3)
        self.assertEqual(self.client.post(API + "/validate", json=self.draft).status_code, 422)
        b["tmc_point"] = dict(point, reference="TMC-7")
        self.assertEqual(self.client.post(API + "/validate", json=self.draft).status_code, 422)
        b["tmc_point"] = dict(point, reference="TMC-2")
        self.assertEqual(self.client.post(API, json=self.draft).status_code, 201)
        plan, _ = load_plan(self.target)
        self.assertEqual([s.tmc_point.reference for s in plan.sites[:2]], ["TMC-1", "TMC-2"])
        self.assertEqual(plan.sites[0].tmc_point.confirmation, "drawing-17")

    def test_legacy_setup_and_clock_history_roundtrip(self):
        self.draft["plan"].pop("clock_checks")
        self.client.post(API + "/validate", json=self.draft).raise_for_status()
        camera = self.draft["settings"]["cameras"][0]
        camera.update(sync_checked_at="2026-01-01T00:00:00+04:00", calibration_id="site-1",
                      clock_offset_ms=10, sync_uncertainty_ms=3)
        measurement = dict(camera_id=camera["camera_id"], reference="signed-log-1",
                           sync_checked_at="2025-01-01T00:00:00+04:00",
                           clock_offset_ms=5, sync_uncertainty_ms=2)
        self.draft["plan"]["clock_checks"] = [measurement]
        self.assertEqual(self.client.post(API, json=self.draft).status_code, 422)
        self.assertFalse(self.library.exists())
        measurement["sync_checked_at"] = "2026-01-01T01:00:00+04:00"
        self.client.post(API, json=self.draft).raise_for_status()
        plan, _ = load_plan(self.target)
        self.assertEqual(plan.clock_checks[0].model_dump(), measurement)

    def test_reduced_scope_and_validated_clock(self):
        draft = self.draft
        selected, = draft["settings"]["cameras"][:1]
        selected.update(camera_id="cam10", calibration_id="F01", sync_uncertainty_ms=12,
                        clock_offset_ms=-23, sync_checked_at=draft["plan"]["tmc_tuesday"]+"T05:30:00+04:00")
        draft["settings"]["cameras"] = [selected]
        site = next(s for s in draft["plan"]["sites"] if s["id"] == selected["site"])
        site.update(camera_id="cam10")
        draft["plan"].update(sites=[site], calendar_confirmed=True)
        response = self.client.post(API, json=draft)
        self.assertEqual(response.status_code, 201, response.text)
        self.assertFalse(response.json()["full_scope"])
        self.assertEqual(response.json()["cameras"], 1)
        plan, config = load_plan(self.target)
        self.assertEqual(plan.problems(config), [])

    def test_no_replacement_even_for_simultaneous_creates(self):
        with ThreadPoolExecutor(2) as pool:
            codes = list(pool.map(lambda _: self.client.post(API, json=self.draft).status_code, range(2)))
        self.assertEqual(sorted(codes), [201, 409])
        sentinel = self.target / "field.sqlite3"
        sentinel.write_bytes(b"untouched")
        self.draft["plan"].update(name="Changed")
        self.assertEqual(self.client.post(API, json=self.draft).status_code, 409)
        self.assertEqual(sentinel.read_bytes(), b"untouched")
        self.assertNotIn("Changed", (self.target / "hsr.json").read_text())

    def test_validation_never_returns_credentials_or_inputs(self):
        def invalid(change):
            data = deepcopy(self.draft)
            change(data["plan"], data["settings"], data["settings"]["cameras"][0])
            for path in (API, API + "/validate"):
                response = self.client.post(path, json=data)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertNotIn("PRIVATE", response.text)
                self.assertNotIn("rtsp://", response.text)
        for fn in (
            lambda p,s,c: c.update(main="rtsp://test:PRIVATE@8.8.8.8/test"),
            lambda p,s,c: c.update(site="wrong"),
            lambda p,s,c: c.update(main=s["cameras"][1]["main"]),
            lambda p,s,c: c.update(camera_id="cam02"),
            lambda p,s,c: c["movement"]["gates"][0].update(line=[.1,.1,.1,.1]),
            lambda p,s,c: s.update(archive="C:/PRIVATE"),
            lambda p,s,c: s.update(workers=[dict(worker_id="remote",ssh_alias="PRIVATE")]),
            lambda p,s,c: p.update(pilot_start="2026-01-01T00:00:00+04:00"),
            lambda p,s,c: p.update(adr_weekend=["2026-01-01"]),
            lambda p,s,c: p.update(atc_start=p["tmc_tuesday"]),
            lambda p,s,c: p.update(name=c["main"]),
            lambda p,s,c: p.update(project_id="../escape"),
            lambda p,s,c: p.update(project_id="CON"),
            lambda p,s,c: p["mapping"]["video_classes"].update(UNKNOWN="LV"),
        ):
            invalid(fn)
        self.assertEqual(self.client.post(API, content=b"PRIVATE").status_code, 422)
        self.assertEqual(self.client.post(API, content=b"X" * 300000).status_code, 413)
        self.assertFalse(self.library.exists())

    def test_block_unmanaged_and_incomplete_folders(self):
        self.client.post(API, json=self.draft).raise_for_status()
        path = self.target / "cameras.json"
        config = json.loads(path.read_bytes())
        config["workers"] = [dict(worker_id="node1",ssh_alias="example")]
        path.write_text(json.dumps(config))
        self.assertEqual(self.client.get(API).json()["skipped"], 1)
        self.assertEqual(self.client.post(API + "/NEW-001/open", json={}).status_code, 409)
        self.assertEqual(self.client.post(API + "/CON/open", json={}).status_code, 404)
        self.select.assert_not_called()
