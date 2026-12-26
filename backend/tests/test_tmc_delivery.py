"""Desktop integration for the project-wide HSR recount supplement."""

import csv
from io import BytesIO, StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from openpyxl import load_workbook
from fastapi import FastAPI
from fastapi.testclient import TestClient

import test_desktop_access as roles
from test_tmc_campaign import _project, _shift
from traffic_api import hsr_survey, tmc_itc, tmc_jobs
from traffic_api.desktop_access import AccessMiddleware
from traffic_api.field_export import NotReady
from traffic_api.hsr_project import clock_windows
from traffic_api.tmc_delivery import campaign_router
from traffic_api.tmc_source import encode

API = "/api/field/hsr/tmc"


class DesktopCampaign(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.project, self.config = _project(self.home)
        self.access = roles.registry(self.home)
        self.client = self.connect(self.access)

    def connect(self, access):
        app = FastAPI()
        app.add_middleware(AccessMiddleware, access=access)
        app.include_router(campaign_router(self.home, access))
        app.include_router(access.router())
        return self.enterContext(TestClient(app))

    def inventory(self):
        response = self.client.get(API)
        self.assertEqual(response.status_code, 200)
        return response.json()

    def add_shift(self):
        s, c = self.project.sites[-1], self.config.cameras[-1]
        d = _shift(self.home, s, c, next(clock_windows(self.project, s, c)))
        ctx = d["context"]
        with tmc_jobs.database(self.home, write=True) as db:
            db.execute(
                "INSERT INTO jobs (id,camera,shift,context,revision,frozen_digest,status) VALUES (?,?,?,?,?,?,'frozen')",
                (
                    d["job_id"],
                    ctx["camera_id"],
                    ctx["shift_id"],
                    encode(ctx),
                    d["revision"],
                    d["frozen_digest"],
                ),
            )
        return d

    def test_gaps_are_blank_even_before_first_recount(self):
        inventory = self.inventory()
        self.assertEqual(inventory["jobs"], [])
        self.assertEqual(inventory["baseline"]["expected"], 576)
        self.assertEqual(len(inventory["baseline"]["field_evidence_gaps"]), 8)
        query = dict(snapshot=inventory["snapshot"], selection="")
        r = self.client.get(API + "/package", params=query)
        self.assertEqual(r.status_code, 200)
        self.assertIn("no-store", r.headers["cache-control"])
        with ZipFile(BytesIO(r.content)) as z:
            self.assertEqual(json.loads(z.read("manifest.json"))["assessment"], "held")
            rows = list(csv.DictReader(StringIO(z.read("quarter-coverage.csv").decode("utf-8-sig"))))
            self.assertEqual(len(rows), 576)
            self.assertTrue(all(r["Coverage"] == "missing" and not r["Vehicles"] for r in rows))
        self.assertFalse((self.home / tmc_jobs.DATABASE).exists())

    def test_frozen_selection_uses_verified_ledger_and_withholds_unreviewed(self):
        doc = self.add_shift()
        inventory = self.inventory()
        self.assertEqual(inventory["jobs"][0]["job_id"], doc["job_id"])
        query = dict(snapshot=inventory["snapshot"], selection="0")
        with patch.object(tmc_jobs, "download", return_value=encode(doc).encode()) as verify:
            report = self.client.get(API + "/check", params=query).json()
            self.assertEqual(report["complete"], 12)
            self.assertEqual(report["sites"][-1]["missing"], 60)
            self.assertEqual(report["status"], "held")
            self.assertFalse(report["certified"])
            r = self.client.get(API + "/package", params=query)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(verify.call_count, 2)
            with ZipFile(BytesIO(r.content)) as z:
                self.assertEqual(json.loads(z.read("assessment.json"))["covered_quarters"], 12)
                self.assertFalse(json.loads(z.read("manifest.json"))["footage_included"])
                self.assertEqual(len(z.read("weaving-od.csv").splitlines()), 49)
                wb = load_workbook(BytesIO(z.read("campaign.xlsx")), read_only=True)
                self.addCleanup(wb.close)
                coverage = list(wb["Coverage"].values)[1:]
                self.assertEqual(len(coverage), 576)
                self.assertEqual(sum(r[4] is None for r in coverage), 564)
                self.assertEqual(sum(r[4] or 0 for r in coverage), 42)
                movements = list(wb["15-min movements"].values)[1:]
                self.assertEqual(len(movements), 48)
                self.assertTrue(all(sum(r[10:-1]) == r[9] for r in movements))
                splits = list(wb["Weaving OD"].values)[1:]
                self.assertEqual(len(splits), 48)
                self.assertTrue(all(r[5] == r[10] and r[7] == r[5] / r[6] for r in splits))
                self.assertEqual(
                    sum(r[7] or 0 for r in list(wb["Site hours"].values)[1:] if r[4] == "Clock hour"), 42
                )
                self.assertIn(f"recounts/{doc['job_id']}/draft.xlsx", z.namelist())
            doc["itc"]["status"] = "held"
            doc["itc"]["checks"][-1].update(ok=False, detail="Check the shift.")
            verify.return_value = encode(doc).encode()
            report = self.client.get(API + "/check", params=query).json()
            self.assertEqual(report["sites"][-1]["held"], 12)
            self.assertEqual(report["issues"][0]["detail"], "Check the shift.")

    def test_stale_and_duplicate_inputs_never_select_another_draft(self):
        before = self.inventory()["snapshot"]
        doc = self.add_shift()
        after = self.inventory()["snapshot"]
        for route in ("/check", "/package"):
            for token, indexes, code in [
                (before, "0", 409),
                (after, "0,0", 409),
                (after, "2", 409),
                (after, "-1", 422),
                (after, "../", 422),
            ]:
                r = self.client.get(API + route, params=dict(snapshot=token, selection=indexes))
                self.assertEqual(r.status_code, code)
        with patch.object(tmc_jobs, "download", side_effect=NotReady("The source changed.")):
            r = self.client.get(API + "/check", params=dict(snapshot=after, selection="0"))
            self.assertEqual(r.status_code, 409)
            self.assertIn(doc["job_id"][:10], r.json()["detail"])
        self.project.name = "Updated evidence"
        (self.home / "hsr.json").write_text(self.project.model_dump_json(), encoding="utf-8")
        self.assertEqual(
            self.client.get(API + "/package", params=dict(snapshot=after, selection="0")).status_code, 409
        )

    def test_viewer_cannot_download_and_export_role_is_rechecked(self):
        query = dict(snapshot=self.inventory()["snapshot"], selection="")
        self.assertEqual(
            self.client.post(
                roles.ROLE_API, json=dict(sid=roles.MEMBER, name="Observer", role="viewer", revision=0)
            ).status_code,
            200,
        )
        viewer = self.connect(roles.registry(self.home, roles.MEMBER))
        self.assertEqual(viewer.get(API + "/check", params=query).status_code, 200)
        self.assertEqual(viewer.get(API + "/package", params=query).status_code, 403)
        with patch.object(self.access, "require_permission", side_effect=PermissionError):
            self.assertEqual(self.client.get(API + "/package", params=query).status_code, 403)

    def test_field_all_pairs_mode_matches_recount_and_does_not_mutate_the_field_plan(self):
        site, camera = self.project.sites[-1], self.config.cameras[-1]
        camera.movement["routes"] = []
        src = SimpleNamespace(
            original=camera.movement, scope={"site": site.id}, source_id="source", clips=[], continuous=True
        )
        with patch.object(tmc_jobs, "Source", return_value=src):
            plan = tmc_jobs.inventory(self.home, camera.camera_id, "shift")["plan"]
        self.assertEqual(
            [(r["origin"], r["destination"]) for r in plan["routes"]], list(hsr_survey.routes(camera))
        )
        self.assertEqual(len(plan["routes"]), 4)
        self.assertTrue(tmc_itc._layout(plan, camera, site))
        self.assertEqual(camera.movement["routes"], [])
        plan["routes"].pop()
        self.assertFalse(tmc_itc._layout(plan, camera, site))
        with self.assertRaises(ValueError):
            tmc_itc.recorded_plan(dict(camera.movement, kind="turning"))
