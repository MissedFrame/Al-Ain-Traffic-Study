"""Checks against real application-generated archives in isolated projects."""

import csv
from datetime import date
import hashlib
from io import BytesIO
import json
from pathlib import Path
import runpy
import tempfile
import unittest
from zipfile import ZipFile

from traffic_api.hsr_assess import _equal
from traffic_api.hsr_project import Project, Site, template
from traffic_api.hsr_submission import atc_tables
from traffic_api.hsr_survey import ingest, package

verify = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/hsr-survey.py"))["verify"]


def changed_member(archive, path, change):
    """Keep the inventory consistent so the assessment must detect the data error."""
    target = BytesIO()
    with ZipFile(BytesIO(archive)) as z, ZipFile(target, "w") as updated:
        manifest = json.loads(z.read("manifest.json"))
        for item in manifest["files"]:
            data = z.read(item["path"])
            if item["path"] == path:
                data = change(data)
                item.update(size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
            updated.writestr(item["path"], data)
        updated.writestr("manifest.json", json.dumps(manifest))
    return target


class Submission(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        plan, _ = template(date(2027, 1, 11))
        site = next(s for s in plan.sites if s.kind == "ATC")
        site.field_notes, site.latitude, site.longitude = "Clear, no incidents", 24.2, 54.5
        site.directions = ["forward"]
        plan.sites = [site]
        plan.mapping.tube_classes = {"cars": "LV", "UNKNOWN": "UNKNOWN"}
        plan.mapping.approval_reference = "EXAMPLE ONLY"
        (home / "hsr.json").write_text(plan.model_dump_json())
        rows = ["link_id,start_local,direction,vehicle_class,count"]
        for i, t in enumerate(plan.quarters(site)):
            for code, count in [("cars", 3), ("UNKNOWN", int(i == 3))]:
                if i != 4:
                    rows.append(f"{site.id},{t.isoformat()},forward,{code},{count}")
        ingest(home, site.id, "\n".join(rows).encode(), "example.csv")
        with package(home) as handover:
            cls.zip = handover.read()
        with ZipFile(BytesIO(cls.zip)) as z:
            cls.ref = dict(project_id=plan.project_id, **plan.mapping.model_dump(), sheets={
                name: next(csv.reader(z.read(name + ".csv").decode().splitlines()))
                for name in ("ATC", "TMC", "OD")
            })

    def test_reconciles_an_incomplete_week_and_preserves_unknowns(self):
        r = verify(BytesIO(self.zip), assessment=True)
        self.assertEqual(r["evidence_totals"]["ATC"], dict(rows=672, observed=2014, unknown=1))
        self.assertTrue({"coverage", "authority", "counter", "reference"} <= r["blockers"].keys())
        self.assertNotIn("locations", r["blockers"])
        self.assertNotIn("site_log", r["blockers"])
        self.assertFalse(r["certified"])
        with ZipFile(BytesIO(self.zip)) as z:
            hourly = list(csv.DictReader(z.read("ATC hourly.csv").decode().splitlines()))
            self.assertEqual((hourly[0]["total"], hourly[1]["total"]), ("13", ""))
            means = list(csv.DictReader(z.read("ATC averages.csv").decode().splitlines()))
            self.assertEqual({(r["days"], r["mean"]) for r in means if r["hours"] == "24"},
                             {("All", ""), ("Weekday", ""), ("Weekend", "288.0")})

    def test_reference_is_optional_and_cannot_certify_a_submission(self):
        r = verify(BytesIO(self.zip), assessment=True, reference=json.dumps(self.ref))
        self.assertTrue(r["specification"]["matched"])
        self.assertFalse(r["certified"])
        wrong = dict(self.ref, sheets={**self.ref["sheets"], "OD": ["unexpected"]})
        r = verify(BytesIO(self.zip), assessment=True, reference=json.dumps(wrong))
        self.assertEqual(r["specification"]["differences"], ["OD"])
        self.assertIn("reference", r["blockers"])
        with self.assertRaises(ValueError):
            verify(BytesIO(self.zip), assessment=True, reference="{}")

    def test_even_rehashed_inconsistent_reports_fail(self):
        for path, message in (("ATC.csv", "workbook mismatch"), ("raw/atc.csv", "Class count")):
            target = changed_member(self.zip, path, lambda data: data.replace(b",3,", b",4,", 1))
            with self.assertRaisesRegex(ValueError, message):
                verify(target, assessment=True)

    def test_boolean_csv_spelling_must_match_excel(self):
        for flag in (False, True):
            self.assertTrue(_equal(flag, str(flag)))
            for bad in ("", str(not flag), str(int(flag)), str(flag).lower()):
                self.assertFalse(_equal(flag, bad))

    def test_explicit_zero_week_requires_every_source_cell_even_after_codes_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            plan, _ = template(date(2027, 1, 11))
            site = next(s for s in plan.sites if s.kind == "ATC")
            site.directions = ["forward"]
            plan.sites = [site]
            plan.mapping.tube_classes = {"cars": "LV", "vans": "LV"}
            (home / "hsr.json").write_text(plan.model_dump_json())
            rows = ["link_id,start_local,direction,vehicle_class,count"]
            for start in plan.quarters(site):
                for source in plan.mapping.tube_classes:
                    rows.append(f"{site.id},{start.isoformat()},forward,{source},0")
            ingest(home, site.id, "\n".join(rows).encode(), "zeros.csv")
            with package(home) as handle:
                archive = handle.read()
        result = verify(BytesIO(archive), assessment=True)
        self.assertEqual(result["evidence_totals"]["ATC"], dict(rows=672, observed=0, unknown=0))
        self.assertNotIn("coverage", result["blockers"])
        for case, change, message in (
            ("header only", lambda d: d.splitlines(keepends=True)[0], "ATC coverage"),
            ("missing zero", lambda d: d.replace(d.splitlines(keepends=True)[1], b"", 1), "ATC coverage"),
            ("duplicate zero", lambda d: d + d.splitlines(keepends=True)[1], "Duplicate normalized"),
            ("duplicate replaces missing", lambda d: d.replace(b",vans,", b",cars,", 1), "Duplicate normalized"),
            ("incorrect exclusion", lambda d: d.replace(b",True", b",False", 1), "ATC schedule flag"),
        ):
            with self.subTest(case=case):
                changed = changed_member(archive, "raw/atc.csv", change)
                verify(changed)
                with self.assertRaisesRegex(ValueError, message):
                    verify(changed, assessment=True)

    def test_partial_and_missing_quarters_preserve_zero_and_incomplete_merged_classes(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            plan, _ = template(date(2027, 1, 11))
            site = next(s for s in plan.sites if s.kind == "ATC")
            site.directions = ["forward"]
            plan.sites = [site]
            plan.mapping.tube_classes = {"cars": "LV", "vans": "LV", "trucks": "HV"}
            (home / "hsr.json").write_text(plan.model_dump_json())
            first = next(plan.quarters(site)).isoformat()
            data = ("link_id,start_local,direction,vehicle_class,count\n"
                    f"{site.id},{first},forward,cars,7\n"
                    f"{site.id},{first},forward,trucks,0\n"
                    f"{site.id},2027-01-18T00:00:00+04:00,forward,trucks,4\n")
            ingest(home, site.id, data.encode(), "partial.csv")
            with package(home) as handle:
                archive = handle.read()
        result = verify(BytesIO(archive), assessment=True)
        self.assertIn("coverage", result["blockers"])
        self.assertEqual(result["evidence_totals"]["ATC"]["observed"], 7)
        with ZipFile(BytesIO(archive)) as z:
            rows = csv.DictReader(z.read("ATC.csv").decode().splitlines())
            first, second = next(rows), next(rows)
            self.assertEqual((first["coverage"], first["observed_total"], first["missing_source_classes"]),
                             ("partial", "7", "vans"))
            self.assertEqual((first["class_LV"], first["class_HV"]), ("", "0"))
            self.assertEqual((second["coverage"], second["observed_total"]), ("missing", ""))
        changed = changed_member(archive, "raw/atc.csv", lambda d: d.replace(b",cars,", b",vans,", 1))
        with self.assertRaisesRegex(ValueError, "ATC missing source classes"):
            verify(changed, assessment=True)

    def test_incomplete_peak_period_is_blank_and_ties_use_earliest_start(self):
        plan, _ = template(date(2027, 1, 11))
        site = next(s for s in plan.sites if s.kind == "ATC")
        records = {("ATC", site.id, t.isoformat(), "in"): dict(coverage="complete", observed_total=0, counts={})
                   for i, t in enumerate(plan.quarters(site)) if i < 96 and i != 31}
        tables = {name: rows for name, _, rows in atc_tables(records, {})}
        self.assertEqual(tables["ATC peaks"][0][-2:], [None, None])
        self.assertEqual(tables["ATC peaks"][1][-2:], ["12:00", 0])
        self.assertTrue(all(row[-1] is None for row in tables["ATC averages"]))

    def test_invalid_survey_metadata(self):
        for fields in (dict(latitude=24), dict(latitude=91, longitude=50), dict(field_notes=" =cmd")):
            with self.assertRaises(ValueError):
                Site(id="a", name="x", kind="ATC", directions=["forward"], **fields)
        plan, _ = template(date(2027, 1, 11))
        data = plan.model_dump(mode="json")
        data["od_review"] = [dict(location_id="F09-TMC-1", origin="A", destination="B", count=2,
                                  method="manual", reference="paper", reviewer="Verifier",
                                  start_local="2027-01-11T06:00")]
        with self.assertRaisesRegex(ValueError, "scheduled weaving"):
            Project.model_validate_json(json.dumps(data))
        data["od_review"][0]["start_local"] = "2027-01-12T06:00"
        data["od_review"] *= 2
        with self.assertRaisesRegex(ValueError, "Duplicate OD"):
            Project.model_validate_json(json.dumps(data))
