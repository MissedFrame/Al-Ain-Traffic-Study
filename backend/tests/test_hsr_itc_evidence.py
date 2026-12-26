"""ITC form and raw workbook checks run only on isolated, disposable project files."""
import csv
from datetime import date, timedelta
from io import StringIO
import json
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from traffic_api import hsr_itc_evidence as audit
from traffic_api.hsr_evidence_form import apply_form, form
from traffic_api.hsr_project import ITC_CLASSES, ATC_CLASSES, Mapping, template, effective_class, load_plan
from traffic_api.hsr_survey import collect, ingest, package, routes
from traffic_api.hsr_submission import checklist

verify = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/hsr-survey.py"))["verify"]


def rows(archive, sheet):
    return list(csv.DictReader(StringIO(archive.read(sheet + ".csv").decode())))


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        plan, _ = template(date(2027, 1, 11))
        self.site = next(s for s in plan.sites if s.kind == "ATC")
        self.key = self.site.id
        plan.sites = [self.site]
        self.start = next(plan.quarters(self.site))
        self.path = self.home / "hsr.json"
        self.path.write_text(plan.model_dump_json())
        self.data = form(self.home)
        self.check = dict(location_id=self.key, movement="forward", start_local=self.start.isoformat(),
                          counts={k: int(k=="CAR") for k in ATC_CLASSES}, reviewer="QA2", reference="TALLY-9")
        self.log = dict(location_id=self.key, day=self.start.date().isoformat(), weather="Clear",
                        incidents="None", roadworks="None", supervisor="QA", reference="LOG-1")

    def save(self):
        apply_form(self.home, json.dumps(self.data).encode())
        return load_plan(self.home)[0]

    def video_form(self):
        plan, config = template(date(2027, 1, 11))
        plan.sites = [plan.sites[0]]
        config.cameras = config.cameras[:1]
        plan.mapping.tube_classes = {}
        plan.mapping.approval_reference = "Class register 6"
        self.path.write_text(plan.model_dump_json())
        self.camera_path = self.home / "cameras.json"
        self.camera_path.write_text(config.model_dump_json())
        self.data = form(self.home)
        self.key = plan.sites[0].id
        gate = config.cameras[0].movement["gates"][0]["name"]
        self.point = dict(reference="TMC-1", crs="Survey grid", confirmation="Drawing 6",
                          gate_arms={gate: "East arm"})
        return plan, config

    def test_existing_video_project_can_confirm_and_correct_a_location(self):
        plan, config = self.video_form()
        camera = self.camera_path.read_bytes()
        status, _ = collect(self.home, plan, config)
        self.assertIn("ttm_" + self.key, status["submission"]["blockers"])
        self.assertNotIn("map", status["submission"]["blockers"])
        self.assertNotIn("counter codes", status["message"])
        details = self.data["locations"][self.key]
        self.assertIsNone(details["tmc_point"])
        details.update(latitude=24.1, longitude=54.2, tmc_point=self.point)
        updated = self.save()
        self.assertEqual(updated.sites[0].tmc_point.model_dump(), self.point)
        status, _ = collect(self.home, updated, config)
        self.assertNotIn("ttm_" + self.key, status["submission"]["blockers"])
        self.assertEqual(status["sites"][0]["expected"], 72)
        self.data = form(self.home)
        self.assertEqual(self.data["locations"][self.key].pop("tmc_point"), self.point)
        self.data["locations"][self.key]["field_notes"] = "Revised field notes"
        self.assertEqual(self.save().sites[0].tmc_point.model_dump(), self.point)
        self.data = form(self.home)
        self.data["locations"][self.key]["tmc_point"] = None
        self.assertIsNone(self.save().sites[0].tmc_point)
        self.assertEqual(self.camera_path.read_bytes(), camera)

    def test_location_changes_cannot_change_scope_or_bind_nonexistent_gates(self):
        self.assertNotIn("tmc_point", self.data["locations"][self.key])
        self.data["locations"][self.key]["tmc_point"] = None
        with self.assertRaises(ValueError):
            self.save()
        self.video_form()
        before = self.path.read_bytes()
        gate = next(iter(self.point["gate_arms"]))
        for change in (
            dict(reference="TMC-8"), dict(confirmation="PENDING"), dict(camera_id="cam09"),
            dict(gate_arms={"not in this camera": "North"}),
            dict(gate_arms={gate: "East", gate+" ": "South"}),
        ):
            self.data["locations"][self.key]["tmc_point"] = dict(self.point, **change)
            with self.subTest(fields=change), self.assertRaises(ValueError):
                self.save()
            self.assertEqual(self.path.read_bytes(), before)

    def test_live_video_mapping_reports_collapsed_codes_even_with_a_reference(self):
        plan, config = self.video_form()
        plan.itc.variation_reference = "Survey class variation 12"
        plan.mapping.video_classes = {
            key: "UNKNOWN" if key == "UNKNOWN" else ("Car" if key == "CAR" else "CAR")
            for key in ITC_CLASSES
        }
        status, _ = collect(self.home, plan, config)
        self.assertIn("video_mapping", status["submission"]["blockers"])
        self.assertFalse(status["mapping_verified"])

    def test_adr_weekend_adds_periods_without_substituting_for_weekday_evidence(self):
        plan, config = self.video_form()
        plan.calendar_confirmed = True
        plan.adr_weekend = [date(2027, 1, 16)]
        plan.weekend_reference = "To be confirmed"
        plan.itc.dates_reference = "Pending"
        plan.mapping.approval_reference = "N/A"
        plan.holidays = list(plan.adr_weekend)
        status, _ = collect(self.home, plan, config)
        self.assertEqual(status["sites"][0]["expected"], 108)
        self.assertTrue({"calendar", "dates_reference", "adr_weekend", "video_mapping"}
                        <= status["submission"]["blockers"].keys())
        plan.weekend_reference = "ADR dates 6"
        plan.itc.dates_reference = "School calendar 10"
        plan.mapping.approval_reference = "Class register 6"
        plan.holidays = []
        clean, _ = collect(self.home, plan, config)
        self.assertFalse({"calendar", "dates_reference", "adr_weekend", "video_mapping"}
                         & clean["submission"]["blockers"].keys())
        self.assertEqual(clean["sites"][0]["expected"], 108)

    def test_placeholder_review_evidence_does_not_clear_site_checks(self):
        plan, config = self.video_form()
        start = next(plan.quarters(plan.sites[0]))
        self.data["itc"]["field_logs"] = [
            dict(self.log, location_id=self.key, day=start.date().isoformat(), supervisor="TBD")
        ]
        movement = next(iter(routes(config.cameras[0]).values()))
        self.data["itc"]["count_checks"] = [dict(
            self.check, location_id=self.key, start_local=start.isoformat(), movement=movement,
            counts={k: 0 for k in ITC_CLASSES if k != "UNKNOWN"}, reference="PENDING",
        )]
        status, _ = collect(self.home, self.save(), config)
        self.assertTrue({"video_samples", "video_logs"} <= status["submission"]["blockers"].keys())

    def test_detailed_decisions_preserve_uncertainty(self):
        self.assertEqual(set(self.data["mapping"]["video_classes"]), set(ITC_CLASSES))
        self.assertEqual(set(self.data["mapping"]["tube_classes"]), set(ATC_CLASSES))
        codes = self.data["mapping"]["video_classes"]
        for code in ITC_CLASSES:
            self.assertEqual(effective_class(dict(auto="HV", manual=code, conflict=True), codes), code)
        self.assertEqual(effective_class(dict(auto="HV", itc_auto="BUS"), codes), "BUS")
        self.assertEqual(effective_class(dict(auto="HV", conflict=1, itc_auto="BUS"), codes), "UNKNOWN")
        self.assertEqual(effective_class(dict(auto="MV", manual="HV"), codes), "UNKNOWN")
        self.assertEqual(effective_class(dict(auto="MV"), codes), "UNKNOWN")
        self.assertEqual(effective_class(dict(auto="MV"), Mapping().video_classes), "MV")

    def test_evidence_changes_are_versioned_and_do_not_edit_media(self):
        original = self.path.read_bytes()
        self.data["itc"].update(field_logs=[self.log], count_checks=[self.check], police_noc="REAL-REFERENCE-HERE")
        self.data["locations"][self.key].update(latitude=24.12, longitude=54.3)
        plan = self.save()
        self.assertEqual(plan.sites[0].latitude, 24.12)
        self.assertEqual(next(self.home.glob("hsr-before-*.json")).read_bytes(), original)
        self.assertEqual(len(plan.itc.field_logs), 1)
        with self.assertRaisesRegex(ValueError, "stale"):
            self.save()
        self.data = form(self.home)
        self.data["locations"][self.key]["directions"] = []
        with self.assertRaises(ValueError):
            self.save()

    def test_bad_evidence_never_replaces_plan(self):
        original = self.path.read_bytes()
        for values in (
            {"field_logs":[self.log,self.log]}, {"field_logs":[dict(self.log, day="2027-01-18")]},
            {"count_checks":[dict(self.check, counts={"CAR": 1})]}, {"count_checks":[self.check, self.check]},
            {"count_checks":[dict(self.check, movement="near")]},
            {"count_checks":[dict(self.check, start_local="2027-01-11T00:01:00+04:00")]},
            {"max_class_difference":-1}, {"notice_reference":"@formula"},
            {"notified_at":"2027-01-05T00:00"}, {"counter_validation":"rtsp://user:secret@camera"},
        ):
            self.data = form(self.home)
            self.data["itc"].update(values)
            with self.subTest(fields=list(values)), self.assertRaises(ValueError):
                self.save()
            self.assertEqual(self.path.read_bytes(), original)

    def test_notification_before_first_window_and_scope(self):
        self.data["itc"].update(notice_reference="REF", notified_at=(self.start-timedelta(hours=48)).isoformat())
        plan = self.save()
        self.assertNotIn("notice_time", checklist(plan, [])["blockers"])
        plan.itc.notified_at += timedelta(seconds=1)
        self.assertIn("notice_time", checklist(plan, [])["blockers"])
        full, _ = template(date(2027,1,11))
        full.tmc_tuesday += timedelta(weeks=1)
        self.assertFalse(full.full_scope)
        full.tmc_tuesday -= timedelta(weeks=1)
        next(s for s in full.sites if s.kind=="ATC").directions = ["one"]
        self.assertFalse(full.full_scope)

    def test_excluded_zero_preserves_original_and_suppresses_rollup(self):
        quarter = self.start+timedelta(minutes=15)
        self.data["itc"].update(
            field_logs=[self.log], count_checks=[self.check], max_class_difference=0, max_total_difference=0,
            tolerances_reference="SIGNED-CRITERIA",
            outages=[dict(location_id=self.key, start_local=quarter.isoformat(), direction="forward",
                          reason="Equipment failed")])
        plan = self.save()
        records = ["link_id,start_local,direction,vehicle_class,count"]
        for i in range(4):
            for code in ATC_CLASSES:
                stamp=(self.start+timedelta(minutes=15*i)).isoformat()
                records.append(f"{self.key},{stamp},forward,{code},{int(i==0 and code=='CAR')}")
        ingest(self.home,self.key,"\n".join(records).encode(),"test.csv")
        status,_ = collect(self.home,plan,None)
        self.assertEqual(status["excluded_quarters"],1)
        self.assertEqual(status["sites"][0]["partial"],3)
        with package(self.home) as handle:
            checked = verify(handle, assessment=True)
            self.assertIn("outages", checked["blockers"])
            self.assertNotIn("count_differences", checked["blockers"])
            self.assertFalse(checked["checks_complete"])
            with ZipFile(handle) as z:
                self.assertEqual(sum(bool(r["excluded_reason"]) for r in rows(z,"Raw ATC")), 7)
                self.assertEqual(rows(z,"ATC hourly")[0]["total"],"")
                self.assertEqual(rows(z,"Independent counts")[-1]["comparison"],"within limit")
                self.assertEqual(rows(z,"Field log")[0]["supervisor"],"QA")

    def test_mismatched_classes_fail_even_with_equal_total(self):
        self.data["itc"].update(count_checks=[self.check], max_class_difference=0, max_total_difference=0,
                                 tolerances_reference="QA")
        plan = self.save()
        key = ("ATC", self.key, self.start.isoformat(),"forward")
        item = dict(coverage="complete",observed_total=1,counts={"BUS":1})
        self.assertIn("count_differences", audit.review_blockers(plan,{key:item}))
        item["counts"] = {"UNKNOWN":1}
        self.assertIn("count_differences", audit.review_blockers(plan,{key:item}))
        item["counts"] = {"CAR":1}
        self.assertFalse(audit.review_blockers(plan,{key:item}))
        plan.itc.max_total_difference = None
        self.assertIn("count_differences", audit.review_blockers(plan,{key:item}))

    def test_raw_excel_pagination_never_loses_an_observation(self):
        with patch.object(audit,"MAX_RAW_ROWS",2):
            pages = [(name,list(items)) for name,_,items in audit._sheets("Raw ATC",["x"],iter(range(5)))]
        self.assertEqual(pages,[("Raw ATC",[0,1]),("Raw ATC 2",[2,3]),("Raw ATC 3",[4])])
