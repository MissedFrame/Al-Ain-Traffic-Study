"""Rehashed paired XLSX/CSV edits must not pass the evidence replay."""

import csv
from datetime import date, datetime, timedelta
from hashlib import sha256
from io import BytesIO, StringIO
import json
from pathlib import Path
import runpy
import tempfile
import unittest
from uuid import uuid4
from zipfile import ZipFile

from openpyxl import load_workbook

from study_classification.itc import detail
from traffic_api.field_export import Decision, save_label
from traffic_api.field_store import FieldStore
from traffic_api.hsr_od import ODReview
from traffic_api.hsr_project import Outage, template
from traffic_api.hsr_survey import ingest, package

verify = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/hsr-survey.py"))["verify"]


def assess(data, **options):
    return verify(BytesIO(data), assessment=True, **options)


def rebuild(data, edit):
    """Refresh the inventory so that verification must actually reconcile the contents."""
    with ZipFile(BytesIO(data)) as z:
        parts = {name: z.read(name) for name in z.namelist() if name != "manifest.json"}
        manifest = json.loads(z.read("manifest.json"))
    edit(parts)
    result = BytesIO()
    with ZipFile(result, "w") as z:
        manifest["files"] = []
        for name, content in parts.items():
            manifest["files"].append(dict(path=name, size_bytes=len(content), sha256=sha256(content).hexdigest()))
            z.writestr(name, content)
        z.writestr("manifest.json", json.dumps(manifest))
    return result.getvalue()


def change_table(data, sheet, column=None, value=None, number=2):
    def edit(parts):
        name = sheet + ".csv"
        book = load_workbook(BytesIO(parts["survey.xlsx"]))
        if column is None:
            del book[sheet]
            del parts[name]
        else:
            rows = list(csv.reader(StringIO(parts[name].decode("utf-8"))))
            index = rows[0].index(column)
            rows[number - 1][index] = value
            book[sheet].cell(number, index + 1).value = value
            buf = StringIO(newline="")
            csv.writer(buf).writerows(rows)
            parts[name] = buf.getvalue().encode()
        output = BytesIO()
        book.save(output)
        book.close()
        parts["survey.xlsx"] = output.getvalue()

    return rebuild(data, edit)


def change_first(data, name, fields, *, event=False):
    def edit(parts):
        rows = list(map(json.loads, parts[name].splitlines()))
        row = rows[0]["event"] if event else rows[0]
        row.update(fields)
        parts[name] = b"".join(json.dumps(r).encode() + b"\n" for r in rows)

    return rebuild(data, edit)


def counter_archive(home):
    plan, _ = template(date(2027, 1, 11))
    site = next(s for s in plan.sites if s.kind == "ATC")
    site.directions = ["in"]
    plan.sites = [site]
    plan.mapping.tube_classes = {"vehicle": "CAR"}
    plan.mapping.approval_reference = "DEMONSTRATION ONLY"
    times = list(plan.quarters(site))
    plan.itc.outages = [Outage(location_id=site.id, start_local=times[-1], direction="in", reason="Sensor fault")]
    (home / "hsr.json").write_text(plan.model_dump_json())
    rows = ["link_id,start_local,direction,vehicle_class,count"]
    for i, t in enumerate(times):
        rows.append(f"{site.id},{t.isoformat()},in,vehicle,{4 if i == 3 else 3}")
    ingest(home, site.id, "\n".join(rows).encode(), "sample.csv")
    with package(home) as f:
        return f.read()


def video_archive(home):
    plan, config = template(date(2027, 1, 11))
    plan.sites = [next(s for s in plan.sites if s.kind == kind) for kind in ("TMC", "OD")]
    plan.pilot_start = datetime.fromisoformat("2027-01-12T06:00:00+04:00")
    config.cameras = [c for c in config.cameras if c.camera_id in {s.camera_id for s in plan.sites}]
    config.reserve_gib = 1
    for cam in config.cameras:
        cam.clock_offset_ms, cam.sync_uncertainty_ms = 0, 5
        cam.sync_checked_at, cam.calibration_id = plan.pilot_start.isoformat(), "Test"
        cam.movement["gates"].append(dict(name="C", line=[0.03, 0.75, 0.97, 0.75],
                                          enter_direction="positive_to_negative"))
        cam.movement["routes"].append(dict(origin="A", destination="C", turn="Right"))
    plan.od_review = [ODReview(location_id=plan.sites[1].id, start_local=plan.pilot_start.isoformat(),
                               origin="A", destination=dest, count=1, method="manual", reviewer="Test",
                               reference="Independent sample") for dest in ("B", "C")]
    (home / "hsr.json").write_text(plan.model_dump_json())
    (home / "cameras.json").write_text(config.model_dump_json())
    store = FieldStore(home)
    store.initialize(config)
    for site, cam in zip(plan.sites, config.cameras, strict=True):
        session, shift, epoch = (str(uuid4()) for _ in range(3))
        path = home / "recordings" / cam.camera_id / epoch / "segment-000000000.mp4"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"synthetic recording fixture")
        start = (plan.pilot_start - timedelta(seconds=120)).isoformat()
        duration = 144 if site.kind == "TMC" else 1020
        store.add(cam, dict(epoch=epoch, sequence=0, path=path, sha256=sha256(path.read_bytes()).hexdigest(),
                            started_at=start, duration_seconds=duration, shift_id=shift))
        result = dict(
            camera_id=cam.camera_id, epoch=epoch, sequence=0, session_id=session,
            session_started_at=start, frames=duration * 25, session_frames=duration * 25,
            tracks=2, counts={"LV": 2}, crossings=0, events=[], movement_config=cam.movement,
            clock_offset_ms=0, sync_checked_at=cam.sync_checked_at, sync_uncertainty_ms=5,
            calibration_id="Test", gate_events=[], movement_quality={},
            movements=[
                dict(track_id=i, movement_index=1, entry_elapsed_us=122000000, exit_elapsed_us=123000000,
                     origin="A", destination=dest, turn=turn, study_class="LV")
                for i, dest, turn in ((1, "B", "Through"), (2, "C", "Right"))
            ],
            tracks_detail=[
                dict(track_id=i, study_class="LV", first_frame=1, last_frame=3120,
                     reason="conflict" if i == 2 and site.kind == "TMC" else "supported",
                     supporting_views=4, **detail("LV", 4, {"sedan": 4}))
                for i in (1, 2)
            ],
        )
        store.finish(store.next_segment(cam.camera_id), result=result)
        if site.kind == "TMC":
            for n, label in enumerate(("CAR", "VAN")):
                save_label(home, cam.camera_id, Decision(shift_id=shift, session_id=session, track_id=1,
                           revision=n, label=label, reviewer="Tester", reviewer_evidence="Test weight log"))
    with package(home, media=True) as f:
        return f.read()


class AssessmentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as home:
            cls.counter = counter_archive(Path(home).resolve())
        with tempfile.TemporaryDirectory() as home:
            cls.video = video_archive(Path(home).resolve())

    def test_counter_outage_retained_in_raw_only_and_partial_reference_flagged(self):
        with ZipFile(BytesIO(self.counter)) as z:
            plan = json.loads(z.read("handover/plan.json"))
            ref = dict(project_id=plan["project_id"], **plan["mapping"], sheets={
                name[:-4]: next(csv.reader(StringIO(z.read(name).decode())))
                for name in z.namelist() if name.endswith(".csv") and "/" not in name
            })
            self.assertEqual(next(csv.DictReader(StringIO(z.read("ATC hourly.csv").decode())))["total"], "13")
        result = assess(self.counter, reference=json.dumps(ref))
        self.assertEqual(result["evidence_totals"]["ATC"]["observed"], 671 * 3 + 1)
        self.assertEqual(result["workbook_rows"]["Raw ATC"], 672)
        self.assertIn("outages", result["blockers"])
        self.assertTrue(result["specification"]["complete"])
        self.assertFalse(result["checks_complete"])
        self.assertFalse(result["certified"])
        del ref["sheets"]["ATC peaks"]
        result = assess(self.counter, reference=json.dumps(ref))
        self.assertIn("reference", result["blockers"])
        self.assertEqual(result["specification"]["missing_sheets"], ["ATC peaks"])
        self.assertFalse(result["specification"]["complete"])

    def test_recalculates_all_counter_summaries_from_quarters(self):
        for name, column in (("ATC hourly", "total"), ("ATC peaks", "hour_total"),
                             ("ATC daily", "total"), ("ATC averages", "mean"),
                             ("ATC charts", "vehicles"), ("Raw ATC", "count")):
            with self.subTest(sheet=name), self.assertRaisesRegex(ValueError, name + " row"):
                assess(change_table(self.counter, name, column, 999))

    def test_replays_original_counter_csv(self):
        def edit(parts):
            info = json.loads(parts["raw/tubes.json"])
            entry = info[0]
            data = parts.pop(entry["path"]).replace(b",vehicle,3\n", b",vehicle,9\n", 1)
            entry["sha256"] = sha256(data).hexdigest()
            entry["path"] = "raw/tubes/" + entry["sha256"] + ".csv"
            parts[entry["path"]] = data
            parts["raw/tubes.json"] = json.dumps(info).encode()

        with self.assertRaisesRegex(ValueError, "original counter CSV"):
            assess(rebuild(self.counter, edit))

    def test_rejects_missing_table_and_suppressed_blocker(self):
        with self.assertRaisesRegex(ValueError, "required worksheet ATC averages"):
            assess(change_table(self.counter, "ATC averages"))

        def edit(parts):
            check = json.loads(parts["submission-check.json"])
            del check["blockers"]["outages"]
            parts["submission-check.json"] = json.dumps(check).encode()

        with self.assertRaisesRegex(ValueError, "Submission blockers"):
            assess(rebuild(self.counter, edit))

    def test_no_interpretation_of_a_partial_turn_blank_as_zero(self):
        result = assess(self.video)
        self.assertEqual(result["evidence_totals"]["TMC"], dict(rows=3, observed=2, unknown=1))
        self.assertEqual(result["evidence_totals"]["OD"]["unknown"], 0)
        with ZipFile(BytesIO(self.video)) as z:
            self.assertEqual(json.loads(z.read("quality.json"))["issues"]["tmc_unresolved_class_conflicts"], 1)
        with self.assertRaisesRegex(ValueError, "Class count"):
            assess(change_table(self.video, "TMC", "class_VAN", None))
        with self.assertRaisesRegex(ValueError, "Class count"):
            assess(change_table(self.video, "TMC", "class_CAR", 0))

    def test_rechecks_video_aggregations_and_od_shares(self):
        for name, col in (("TMC approach 15", "total"), ("TMC junction hourly", "class_CAR"),
                          ("TMC peaks", "total"), ("OD", "origin_share_pct"),
                          ("OD comparison", "difference_pp"), ("OD matrix", "tracked_pct_B"),
                          ("Raw movements", "revision")):
            with self.subTest(sheet=name), self.assertRaisesRegex(ValueError, name):
                assess(change_table(self.video, name, col, 99))

    def test_validates_automatic_votes_and_final_manual_decision(self):
        for fields, error in ((dict(manual="BUS"), "review history"), (dict(revision=3), "review history"),
                              (dict(reviewer_evidence=None), "review history"), (dict(itc_auto="BUS"), "votes"),
                              (dict(study_class="CAR"), "reviewed evidence"), (dict(sequence=8), "segment")):
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, error):
                assess(change_first(self.video, "raw/video-events.ndjson", fields, event=True))
        with self.assertRaisesRegex(ValueError, "review history"):
            assess(change_first(self.video, "handover/reviews.ndjson", dict(revision=3)))

    def test_missing_coverage_and_incorrect_exclusions_cannot_be_hidden(self):
        with self.assertRaisesRegex(ValueError, "TMC coverage"):
            assess(change_first(self.video, "handover/segments.ndjson", dict(duration_seconds=1020)))

        def edit(parts):
            raw = parts["raw/video-events.ndjson"].splitlines()
            entry = json.loads(raw[0])
            entry["excluded_reason"] = "off_schedule_video_events"
            parts["raw/video-events.ndjson"] = b"\n".join([json.dumps(entry).encode(), *raw[1:]])

        with self.assertRaisesRegex(ValueError, "exclusion differs"):
            assess(rebuild(self.video, edit))
