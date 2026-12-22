"""OD matrix, independent count comparison and incomplete evidence, in isolated field homes."""

import csv
from datetime import date, datetime
import hashlib
from io import BytesIO, StringIO
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4
from zipfile import ZipFile

from openpyxl import load_workbook

from traffic_api.field_store import FieldStore
from traffic_api.hsr_od import ODReview, review_index
from traffic_api.hsr_project import Project, template
from traffic_api.hsr_reporting import build_package
from traffic_api.hsr_survey import package


SITE = "F09-TMC-1"
Q1 = "2027-01-12T06:00:00+04:00"
Q2 = "2027-01-12T06:15:00+04:00"
verify = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/hsr-survey.py"))["verify"]


def interval(origin, destination, **kwargs):
    return dict(
        dict(
            location_id=SITE,
            kind="OD",
            start_local=Q1,
            movement=f"{origin} to {destination}",
            origin=origin,
            destination=destination,
            coverage="complete",
        ),
        **kwargs,
    )


A = interval("Main", "Through")
B = interval("Main", "Off")
C = interval("Ramp", "Through")
D = interval("Ramp", "Off")


def reference(route, count, **kwargs):
    return dict(
        {k: route[k] for k in ("location_id", "start_local", "origin", "destination")},
        count=count,
        method="manual",
        reviewer="QA2",
        reference="Sheet17",
        **kwargs,
    )


def read(archive, name):
    return list(csv.DictReader(StringIO(archive.read(name + ".csv").decode("utf-8"))))


class ODTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()

    def delivery(self, grid, events=(), reviews=(), **site):
        handle = build_package(
            self.home,
            project_id="QA",
            intervals=grid,
            events=iter(events),
            od_review=reviews,
            od_sites=[dict(id=SITE, kind="OD", **site)],
            reserve_gib=1,
        )
        self.addCleanup(handle.close)
        archive = ZipFile(handle)
        self.addCleanup(archive.close)
        return archive

    def test_mainline_and_ramp_splits_with_independent_counts(self):
        z = self.delivery(
            [A, B, C, D],
            [dict(A, study_class="LV", conflict=1), B, B, B, D, D],
            [reference(A, 2), reference(B, 2), reference(C, 0), reference(D, 2)],
        )
        main, ramp = read(z, "OD matrix")
        self.assertEqual((main["tracked_pct_Through"], main["tracked_pct_Off"]), ("25.0", "75.0"))
        self.assertEqual((ramp["tracked_pct_Through"], ramp["tracked_pct_Off"]), ("0.0", "100.0"))
        self.assertEqual((main["observed_total"], ramp["observed_total"]), ("4", "2"))
        self.assertNotIn("site_unresolved_gates", main["flags"])
        self.assertIn("reference_disagreement", main["flags"])
        self.assertNotIn("reference_disagreement", ramp["flags"])
        comparisons = {(r["origin"], r["destination"]): r for r in read(z, "OD comparison")}
        row = comparisons["Main", "Through"]
        self.assertEqual((row["tracked_minus_reference"], row["difference_pp"]), ("-1", "-25.0"))
        self.assertEqual((row["reviewer"], row["reference"], row["class_conflicts"]), ("QA2", "Sheet17", "1"))
        quality = json.loads(z.read("quality.json"))
        self.assertEqual(quality["od"]["absolute_count_difference"], 2)
        self.assertEqual(quality["od"]["comparable_cells"], 4)
        self.assertEqual(quality["issues"]["od_disagreement_cells"], 2)
        self.assertEqual(quality["issues"]["od_unresolved_class_conflicts"], 1)
        self.assertEqual(quality["od"], json.loads(z.read("manifest.json"))["quality"]["od"])
        with BytesIO(z.read("survey.xlsx")) as file:
            book = load_workbook(file)
            for name in ("OD matrix", "OD comparison", "OD diagnostics"):
                self.assertEqual(book[name].max_row, len(read(z, name)) + 1)
                self.assertTrue(all(cell.data_type != "f" for row in book[name] for cell in row))
            book.close()

    def test_unresolved_gates_withhold_site_shares_but_preserve_counts_and_reference(self):
        z = self.delivery(
            [A, B, C, D], [A, B, B, B, D, D],
            [reference(A, 2), reference(B, 2), reference(C, 0), reference(D, 2)],
            unresolved=5,
            quality=dict(unmatched_entries=2, unmatched_exits=3, expired_entries=1, observation_gaps=4),
        )
        main, ramp = read(z, "OD matrix")
        for row in (main, ramp):
            self.assertIn("site_unresolved_gates", row["flags"])
            self.assertEqual((row["tracked_pct_Through"], row["tracked_pct_Off"]), ("", ""))
        self.assertEqual((main["observed_total"], main["reference_pct_Off"]), ("4", "50.0"))
        self.assertEqual((ramp["observed_total"], ramp["reference_pct_Off"]), ("2", "100.0"))
        self.assertTrue(all(r["origin_share_pct"] == "" for r in read(z, "OD")))
        for row in read(z, "OD comparison"):
            self.assertIn("site_unresolved_gates", row["origin_flags"])
            self.assertEqual((row["tracked_pct"], row["difference_pp"]), ("", ""))
        diagnostics = read(z, "OD diagnostics")[0]
        self.assertEqual((diagnostics["unmatched_entries"], diagnostics["expired_entries"]), ("2", "1"))
        quality = json.loads(z.read("quality.json"))
        self.assertEqual(quality["issues"]["od_unresolved_gates"], 5)
        self.assertEqual(quality["od"]["absolute_count_difference"], 2)
        self.assertEqual(quality["od"]["tracked_share_groups"], 0)

    def test_blind_spot_stays_separate_from_automated_totals(self):
        z = self.delivery(
            [A, B], [A],
            [reference(A, 2), reference(B, 6, blind=True)],
        )
        m = read(z, "OD matrix")[0]
        self.assertEqual((m["coverage"], m["reference_pct_Off"], m["reference_total"]), ("partial", "75.0", "8"))
        self.assertEqual((m["observed_total"], m["tracked_count_Off"]), ("1", ""))
        self.assertIn("blind", m["flags"])
        self.assertEqual(json.loads(z.read("quality.json"))["issues"]["od_blind_paths"], 1)
        for row in read(z, "OD"):
            self.assertEqual(row["origin_share_pct"], "")
            if row["destination"] == "Off":
                self.assertEqual((row["observed_total"], row["class_UNKNOWN"], row["coverage"]), ("", "", "missing"))
        comparison = read(z, "OD comparison")[0]
        self.assertEqual((comparison["blind"], comparison["tracked_minus_reference"]), ("True", ""))
        no_ref = self.delivery([A, B], [A, B], [reference(A, 1), reference(B, None, blind=True)])
        m = read(no_ref, "OD matrix")[0]
        self.assertEqual((m["tracked_count_Off"], m["reference_count_Off"]), ("1", ""))
        self.assertEqual((m["reference_total"], m["reference_pct_Through"]), ("", ""))
        self.assertIn("partial_reference", m["flags"])

    def test_uncertainty_protects_both_quarters_and_only_the_affected_origin(self):
        after = dict(A, start_local=Q2)
        z = self.delivery(
            [A, B, C, D, after, dict(B, start_local=Q2)],
            [A, C, dict(after, exit_local=Q2, uncertain_quarter=True)],
            [reference(A, 1), reference(B, 0)],
            sync_uncertainty_ms=5,
        )
        first, ramp, following = read(z, "OD matrix")
        self.assertEqual(ramp["tracked_pct_Through"], "100.0")
        for row in (first, following):
            self.assertIn("uncertain_quarter", row["flags"])
            self.assertEqual((row["observed_total"], row["tracked_pct_Through"]), ("1", ""))
        self.assertEqual(first["reference_pct_Through"], "100.0")
        self.assertEqual(json.loads(z.read("quality.json"))["od"]["tracked_movements"], 3)
        self.assertTrue(all(r["tracked_minus_reference"] == "" for r in read(z, "OD comparison")))

    def test_just_outside_exit_is_excluded_with_uncertainty_retained(self):
        event = dict(A, start_local=Q2, exit_local=Q2, uncertain_quarter=True)
        z = self.delivery([A, B], [A, event], sync_uncertainty_ms=5)
        row = read(z, "OD matrix")[0]
        self.assertIn("uncertain_quarter", row["flags"])
        self.assertEqual((row["observed_total"], row["tracked_pct_Through"]), ("1", ""))
        raw = [json.loads(line) for line in z.read("raw/video-events.ndjson").splitlines()]
        self.assertEqual(raw[1]["excluded_reason"], "off_schedule_video_events")
        self.assertEqual(read(z, "OD diagnostics")[0]["excluded_events"], "1")

    def test_window_clock_uncertainty_takes_precedence_over_site_default(self):
        event = dict(A, start_local=Q2, exit_local="2027-01-12T06:15:00.020+04:00",
                     uncertain_quarter=True, sync_uncertainty_ms=25)
        z = self.delivery([A, B], [A, event], sync_uncertainty_ms=5)
        row = read(z, "OD matrix")[0]
        self.assertIn("uncertain_quarter", row["flags"])
        self.assertEqual(row["tracked_pct_Through"], "")

    def test_missing_route_zero_flow_and_sparse_quarters(self):
        z = self.delivery([A, B, dict(A, start_local=Q2)], [dict(A, start_local=Q2)])
        first, second = read(z, "OD matrix")
        self.assertEqual((first["observed_total"], first["tracked_pct_Off"]), ("0", ""))
        self.assertIn("zero_total", first["flags"])
        self.assertIn("incomplete_routes", second["flags"])
        self.assertEqual(second["coverage"], "partial")
        self.assertEqual((second["tracked_count_Off"], second["tracked_pct_Through"]), ("", ""))
        z = self.delivery([A, dict(B, coverage="partial")], [A], [reference(A, 0)])
        row = read(z, "OD matrix")[0]
        self.assertEqual((row["tracked_pct_Through"], row["reference_pct_Through"]), ("", ""))
        self.assertIn("partial_reference", row["flags"])
        z = self.delivery([A], [A], [reference(A, 1)])
        self.assertIn("single_exit", read(z, "OD matrix")[0]["flags"])
        comparison = read(z, "OD comparison")[0]
        self.assertEqual((comparison["tracked_pct"], comparison["reference_pct"]), ("", ""))
        self.assertEqual(comparison["tracked_minus_reference"], "0")
        z = self.delivery([dict(A, destination="")], [dict(A, destination="")])
        self.assertEqual(read(z, "OD")[0]["origin_share_pct"], "")

    def test_reviewed_class_conflicts_stay_auditable(self):
        z = self.delivery(
            [A, B],
            [dict(A, conflict=1, manual="HV", study_class="HV"), dict(B, study_class="LV")],
        )
        quality = json.loads(z.read("quality.json"))
        self.assertEqual(quality["od"]["class_conflicts"], 1)
        self.assertEqual(quality["od"]["unresolved_class_conflicts"], 0)
        self.assertNotIn("od_unresolved_class_conflicts", quality["issues"])
        self.assertEqual(read(z, "OD matrix")[0]["tracked_pct_Through"], "50.0")

    def test_invalid_review_and_route_definitions(self):
        good = reference(A, 1)
        for field, value in (
            ("count", None), ("count", -1), ("count", True), ("count", 0.4),
            ("reviewer", " "), ("reference", "=cmd()"), ("start_local", "2027-01-12 06:01"),
            ("method", "guessed"), ("blind", "true"), ("other", 0),
        ):
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                ODReview(**{**good, field: value})
        with self.assertRaisesRegex(ValueError, "Duplicate OD review"):
            review_index([good, dict(good, start_local="2027-01-12 06:00")])
        with self.assertRaisesRegex(ValueError, "Duplicate OD route"):
            self.delivery([A, dict(A, movement="alias")])
        for bad in (dict(good, location_id="other"), dict(good, start_local=Q2), reference(B, 3)):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "planned weaving"):
                self.delivery([A], reviews=[bad])

    def test_project_validates_site_kind_and_scheduled_quarter(self):
        plan, _ = template(date(2027, 1, 11))
        plan.od_review = [ODReview(**reference(A, 1))]
        self.assertEqual(Project.model_validate_json(plan.model_dump_json()).od_review, plan.od_review)
        for bad in (dict(location_id="F01-TMC-1"), dict(start_local="2027-01-12 09:00")):
            with self.subTest(key=bad), self.assertRaises(ValueError):
                candidate = plan.model_copy(update={"od_review": [ODReview(**{**reference(A, 1), **bad})]})
                Project.model_validate_json(candidate.model_dump_json())

    def test_both_hsr_sites_across_every_scheduled_peak(self):
        plan, _ = template(date(2027, 1, 11))
        grid, events, reviews = [], [], []
        for site in (s for s in plan.sites if s.kind == "OD"):
            for t in plan.quarters(site):
                for i, route in enumerate((A, B, C, D)):
                    item = dict(route, location_id=site.id, start_local=t.isoformat())
                    grid.append(item)
                    events.extend([dict(item, study_class="LV")] * i)
                    reviews.append(ODReview(**reference(item, i)))
        plan.od_review = reviews
        validated = Project.model_validate_json(plan.model_dump_json())
        z = self.delivery(grid, events, validated.od_review)
        summary = json.loads(z.read("quality.json"))["od"]
        self.assertEqual((summary["sites"], summary["origin_quarters"]), (2, 288))
        self.assertEqual((summary["tracked_share_groups"], summary["reference_share_groups"]), (288, 288))
        self.assertEqual((summary["comparable_cells"], summary["disagreement_cells"]), (576, 0))
        self.assertEqual(len(read(z, "OD comparison")), 576)
        self.assertEqual(len(read(z, "OD matrix")), 288)

    def _closed_field_shift(self):
        plan, config = template(date(2027, 1, 11))
        site = next(s for s in plan.sites if s.id == SITE)
        cam = next(c for c in config.cameras if c.camera_id == site.camera_id)
        plan.sites, config.cameras = [site], [cam]
        plan.pilot_start = datetime.fromisoformat(Q1)
        plan.calendar_confirmed = True
        plan.od_review = [ODReview(**reference(interval("A", "B"), 1))]
        config.reserve_gib = 1
        cam.clock_offset_ms, cam.sync_uncertainty_ms = 0, 5
        cam.sync_checked_at, cam.calibration_id = Q1, "Test"
        (self.home / "hsr.json").write_text(plan.model_dump_json())
        (self.home / "cameras.json").write_text(config.model_dump_json())
        store = FieldStore(self.home)
        store.initialize(config)
        epoch = str(uuid4())
        path = self.home / "recordings" / cam.camera_id / epoch / "segment-000000000.mp4"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"synthetic segment metadata fixture")
        store.add(cam, dict(
            epoch=epoch, sequence=0, path=path, sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            started_at=Q1, duration_seconds=901, shift_id=str(uuid4()),
        ))
        result = dict(
            camera_id=cam.camera_id, epoch=epoch, sequence=0, session_id=str(uuid4()),
            session_started_at=Q1, frames=22525, session_frames=22525, tracks=2, counts={"LV": 2},
            crossings=0, events=[], movement_config=cam.movement, clock_offset_ms=0,
            sync_checked_at=Q1, sync_uncertainty_ms=5, calibration_id="Test",
            gate_events=[], movement_quality={"pending_entries": 2},
            movements=[
                dict(track_id=i, movement_index=1, entry_elapsed_us=t - 1000000, exit_elapsed_us=t,
                     origin="A", destination="B", turn="Through", study_class="LV")
                for i, t in enumerate((5000000, 900000000), 1)
            ],
            tracks_detail=[
                dict(track_id=i, study_class="LV", first_frame=1, last_frame=22525,
                     reason="supported", supporting_views=8)
                for i in (1, 2)
            ],
        )
        store.finish(store.next_segment(cam.camera_id), result=result)
        return plan

    def test_closed_field_shift_handover_keeps_near_miss_for_timing_review(self):
        self._closed_field_shift()
        with package(self.home) as handle, ZipFile(handle) as z:
            raw = [json.loads(line) for line in z.read("raw/video-events.ndjson").splitlines()]
            self.assertEqual(len(raw), 2)
            self.assertEqual(raw[1]["excluded_reason"], "off_schedule_video_events")
            row = read(z, "OD comparison")[0]
            self.assertEqual((row["tracked_count"], row["reference_count"]), ("1", "1"))
            self.assertIn("uncertain_quarter", row["origin_flags"])
            self.assertEqual((row["tracked_pct"], row["tracked_minus_reference"]), ("", ""))
            self.assertEqual(read(z, "OD diagnostics")[0]["pending_entries"], "2")

    def test_assess_closed_shift_with_and_without_boolean_blind_declarations(self):
        plan = self._closed_field_shift()
        review = plan.od_review[0]
        for blind in (None, False, True):
            with self.subTest(blind=blind):
                plan.od_review = [] if blind is None else [review.model_copy(update={"blind": blind})]
                (self.home / "hsr.json").write_text(plan.model_dump_json())
                with package(self.home, media=True) as handle:
                    self.assertEqual(verify(handle)["raw_video_files"], 1)
                    result = verify(handle, assessment=True)
                    self.assertFalse(result["certified"])
                    self.assertEqual(result["evidence_totals"]["OD"]["observed"], 1)
                    with ZipFile(handle) as z:
                        row = read(z, "OD comparison")[0]
                        self.assertEqual(row["blind"], "" if blind is None else str(blind))
