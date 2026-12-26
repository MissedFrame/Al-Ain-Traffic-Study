"""Synthetic HSR rehearsal. No field credentials, recordings or approvals are used."""

from copy import deepcopy
import csv
from datetime import date, datetime, timedelta
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from traffic_api import tmc_export, tmc_itc, tmc_jobs, tmc_reports
from traffic_api.field_movements import example_geometry, survey_settings
from traffic_api.field_store import FieldConfig
from traffic_api.hsr_project import DUBAI, Project, TmcPoint, clock_windows, template
from traffic_api.tmc_engine import validate_plan
from traffic_api.tmc_source import NotReady, digest, encode


def _movement(weaving):
    gates = [
        dict(name=name, line=line, role=role, enter_direction="negative_to_positive")
        for name, role, line in (
            ("A", "entry", [0.1, 0.15, 0.45, 0.15]),
            ("B", "entry", [0.55, 0.15, 0.9, 0.15]),
            ("X", "exit", [0.45, 0.85, 0.1, 0.85]),
            ("Y", "exit", [0.9, 0.85, 0.55, 0.85]),
        )
    ]
    routes = [
        dict(origin=a, destination=b, turn="Weaving" if weaving else turn)
        for a, b, turn in (
            ("A", "X", "Through"),
            ("A", "Y", "Left"),
            ("B", "X", "Right"),
            ("B", "Y", "Through"),
        )
    ]
    return dict(kind="weaving" if weaving else "turning", gates=gates, routes=routes)


def _project(home):
    project, config = template(date(2027, 1, 11))
    project.project_id = "SYNTHETIC-TMC"
    project.sites = [s for s in project.sites if s.kind != "ATC"]
    project.calendar_confirmed = True
    project.mapping.approval_reference = "synthetic classes"
    logs, reviews = [], []
    for i, (site, camera) in enumerate(zip(project.sites, config.cameras, strict=True), 1):
        site.latitude, site.longitude = 24 + i / 100, 54 + i / 100
        site.tmc_point = TmcPoint(
            reference=tmc_itc.SITES[site.id]["reference"],
            crs="test grid",
            confirmation=f"synthetic drawing {i}",
        )
        camera.calibration_id = f"synthetic-{i}"
        camera.movement = _movement(site.kind == "OD")
        camera.sync_checked_at = "2027-01-11T22:00:00+04:00"
        camera.clock_offset_ms = -125
        camera.sync_uncertainty_ms = 20
        for day in (date(2027, 1, 12), date(2027, 1, 13)):
            logs.append(
                dict(
                    location_id=site.id,
                    day=day,
                    weather="clear",
                    incidents="none",
                    roadworks="none",
                    supervisor="test operator",
                    reference="synthetic log",
                )
            )
        if site.kind == "OD":
            for q, stamp in enumerate(project.quarters(site)):
                for r, route in enumerate(camera.movement["routes"]):
                    reviews.append(
                        dict(
                            location_id=site.id,
                            start_local=stamp.isoformat(),
                            origin=route["origin"],
                            destination=route["destination"],
                            count=0 if r == 1 and q % 2 == 0 else 1,
                            method="independent",
                            reviewer="test observer",
                            reference="synthetic OD",
                        )
                    )
    evidence = {
        key: f"synthetic {key}"
        for key in (
            "firm_reference",
            "police_noc",
            "method_reference",
            "dates_reference",
            "layout_reference",
            "od_reference",
            "video_validation",
            "tolerances_reference",
            "notice_reference",
        )
    }
    evidence.update(
        field_logs=logs,
        notified_at=datetime(2027, 1, 9, tzinfo=DUBAI),
        max_total_difference=0,
        max_class_difference=0,
    )
    project = Project.model_validate(dict(project.model_dump(), itc=evidence, od_review=reviews))
    config = FieldConfig.model_validate(config.model_dump())
    (home / "hsr.json").write_text(project.model_dump_json(), encoding="utf-8")
    (home / "cameras.json").write_text(config.model_dump_json(), encoding="utf-8")
    return project, config


def _source(camera, window):
    return SimpleNamespace(
        capture_settings={digest(survey_settings(camera.model_dump()))}, scheduled_clock=window.evidence()
    )


def _shift(home, site, camera, window):
    plan = validate_plan(dict(camera.movement, clock_verified=True, clock_offset_ms=window.offset_ms))
    start = window.start - timedelta(seconds=150)
    end = window.end + timedelta(seconds=30)
    duration = (end - start) // timedelta(microseconds=1)
    sid = f"{site.id}-{window.start:%Y%m%d%H}"
    job = digest(["job", sid])
    context = dict(
        site=site.id,
        camera_id=site.camera_id,
        shift_id=sid,
        job_id=job,
        source_id=digest(["source", sid]),
        sessions=[sid],
        start=start.isoformat(),
        end=end.isoformat(),
        continuous=True,
        clock_verified=True,
        session_starts={sid: start.isoformat()},
        session_durations_us={sid: duration},
        duration_us=duration,
        clips=[dict(session_id=sid, seq=0, epoch=sid, sha=digest(["clip", sid]), frames=274500)],
        revision=1,
        frozen=False,
    )
    events, references = [], []
    # One observed trip in the lead-in must stay out of the 12 scheduled quarters.
    trips = [(0, 100)] + [
        (r, 150 + q * 900 + 30 + 20 * r) for q in range(12) for r in range(4) if not (r == 1 and q % 2 == 0)
    ]
    for tid, (r, second) in enumerate(trips, 1):
        route = plan["routes"][r]
        vehicle = ("CAR", "BUS", "VAN", "RIGID2")[r]
        exit_at = start + timedelta(seconds=second)
        entry_us, exit_us = (second - 6) * 1_000_000, second * 1_000_000
        events.append(
            dict(
                id=digest([job, tid]),
                session_id=sid,
                track_id=tid,
                ordinal=1,
                route_id=route["id"],
                origin=route["origin"],
                destination=route["destination"],
                vehicle_class=vehicle,
                decision="accept",
                kind="movement",
                entry_us=entry_us,
                exit_us=exit_us,
                entry_time=(exit_at - timedelta(seconds=6)).isoformat(),
                exit_time=exit_at.isoformat(),
            )
        )
        references.append(
            dict(
                session_id=sid,
                route_id=route["id"],
                vehicle_class=vehicle,
                entry_us=entry_us + 10_000,
                exit_us=exit_us + 10_000,
            )
        )
    score = tmc_reports.score(plan, events, context, references, 50)
    context["validation"] = score
    doc = dict(
        job_id=job,
        plan=plan,
        context=context,
        status="review",
        revision=1,
        created=end.isoformat(),
        events=events,
        original=deepcopy(events),
        history=[],
        sensitivity=False,
        quality={},
        summary=tmc_reports.summary(plan, events, context),
        validation=score,
    )
    source = _source(camera, window)
    binding = tmc_itc.assessment(home, doc, events, source)["binding"]
    context.update(itc_binding=binding, frozen=True)
    doc["status"] = "frozen"
    doc["frozen_digest"] = tmc_jobs._seal(doc, events)
    doc["itc"] = tmc_itc.assessment(home, doc, events, source)
    return doc


def make_campaign():
    """Run the production schedule, summary, matching, assessment and ledger seal for 48 shifts."""
    with TemporaryDirectory() as folder:
        home = Path(folder).resolve()
        project, config = _project(home)
        docs = [
            _shift(home, site, camera, window)
            for site, camera in zip(project.sites, config.cameras, strict=True)
            for window in clock_windows(project, site, camera)
        ]
        return project, docs


class TmcCampaignTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.project, cls.docs = make_campaign()

    def test_verified_synthetic_shift_evidence(self):
        self.assertEqual(len(self.docs), 48)
        self.assertEqual(sum(d["plan"]["kind"] == "weaving" for d in self.docs), 12)
        for doc in self.docs:
            with self.subTest(shift=doc["context"]["shift_id"]):
                check = doc["itc"]
                failed = [c for c in check["checks"] if not c["ok"]]
                self.assertEqual(check["status"], "review", failed)
                self.assertFalse(check["certified"])
                self.assertEqual((check["expected_quarters"], check["covered_quarters"]), (72, 12))
                self.assertEqual(doc["validation"]["matched"], 43)
                self.assertEqual(doc["summary"]["total"], 43)
                quarters = [q for q in doc["summary"]["quarters"] if q["start"] in check["eligible_starts"]]
                self.assertEqual([q["total"] for q in quarters], [3, 4] * 6)
                self.assertEqual(doc["summary"]["peak"]["total"], 14)

    def test_complete_week_includes_two_weaving_sites(self):
        from traffic_api.tmc_campaign import rollup

        result = rollup(self.project, self.docs)
        self.assertEqual(result["status"], "review")
        self.assertEqual(len(result["sites"]), 8)
        self.assertEqual(result["expected_quarters"], 576)
        self.assertEqual(result["covered_quarters"], 576)
        self.assertEqual(result["duplicate_quarters"], 0)
        self.assertFalse(result["certified"])
        quarters = [q for s in result["sites"] for q in s["quarters"]]
        self.assertEqual(sum(q["total"] for q in quarters), 2_016)
        self.assertEqual(sum(q["movements"][1]["total"] == 0 for q in quarters), 288)
        self.assertEqual(sum(m["classes"]["BUS"] for q in quarters for m in q["movements"]), 288)
        for q in quarters:
            self.assertEqual(len(q["movements"]), 4)
            self.assertEqual(q["total"], sum(sum(m["classes"].values()) for m in q["movements"]))

    def test_missing_and_competing_drafts_cannot_complete_a_week(self):
        from traffic_api.tmc_campaign import rollup

        missing = rollup(self.project, self.docs[:-1])
        self.assertEqual(missing["status"], "held")
        self.assertEqual(missing["expected_quarters"], 576)
        self.assertEqual(missing["covered_quarters"], 564)
        self.assertEqual(missing["duplicate_quarters"], 0)
        second = deepcopy(self.docs[-1])
        second["job_id"] = second["context"]["job_id"] = digest(["alternative", second["job_id"]])
        second["frozen_digest"] = tmc_jobs._seal(second, second["events"])
        duplicate = rollup(self.project, [*self.docs, second])
        self.assertEqual(duplicate["status"], "held")
        self.assertEqual(duplicate["duplicate_quarters"], 12)
        self.assertEqual(duplicate["covered_quarters"], 564)
        for result in (missing, duplicate):
            invalid = [q for site in result["sites"] for q in site["quarters"] if q["coverage"] != "complete"]
            self.assertEqual(len(invalid), 12)
            self.assertTrue(all(q["total"] is None and not q["movements"] for q in invalid))

    def test_reused_video_or_wrong_camera_stays_held(self):
        from traffic_api.tmc_campaign import rollup

        changed = deepcopy(self.docs[-1])
        changed["context"]["clips"] = deepcopy(self.docs[-2]["context"]["clips"])
        changed["frozen_digest"] = tmc_jobs._seal(changed, changed["events"])
        reused = rollup(self.project, [*self.docs[:-1], changed])
        self.assertEqual((reused["status"], reused["covered_quarters"]), ("held", 552))
        changed = deepcopy(self.docs[-1])
        changed["context"]["camera_id"] = self.docs[0]["context"]["camera_id"]
        changed["frozen_digest"] = tmc_jobs._seal(changed, changed["events"])
        misplaced = rollup(self.project, [*self.docs[:-1], changed])
        self.assertEqual((misplaced["status"], misplaced["covered_quarters"]), ("held", 564))

    def test_field_sample_presence_is_separate_from_verified_journey_counts(self):
        from traffic_api.tmc_campaign import rollup

        result = rollup(self.project, self.docs)
        self.assertEqual(result["field_evidence_gaps"], list(tmc_itc.SITES))
        self.assertEqual((result["status"], result["covered_quarters"]), ("review", 576))
        self.assertFalse(result["certified"])
        plan = self.project.model_dump()
        classes = {label: 0 for label in self.project.mapping.video_classes.values() if label != "UNKNOWN"}
        sample = dict(
            location_id="F01-TMC-1",
            start_local=next(self.project.quarters(self.project.sites[0])),
            movement="R002 Left",
            counts=classes,
            reference="Tally 17",
            reviewer="Observer 1",
        )
        plan["itc"]["count_checks"] = [
            sample,
            dict(sample, location_id="F01-TMC-2", reviewer="TBD"),
            dict(sample, location_id="F02-TMC-1", reference="pending"),
        ]
        # The register without any selected drafts still reports a documented
        # independent zero. It grants no coverage credit for that observation.
        baseline = rollup(Project.model_validate(plan), [])
        self.assertEqual(baseline["field_evidence_gaps"], list(tmc_itc.SITES)[1:])
        self.assertEqual((baseline["status"], baseline["covered_quarters"]), ("held", 0))

    def test_optional_adr_weekend_applies_only_to_two_sites(self):
        from traffic_api.tmc_campaign import rollup

        plan = Project.model_validate(
            dict(
                self.project.model_dump(),
                adr_weekend=[date(2027, 1, 16)],
                weekend_reference="synthetic agreement",
            )
        )
        result = rollup(plan, [])
        self.assertEqual(result["expected_quarters"], 648)
        self.assertEqual([s["expected_quarters"] for s in result["sites"]], [108, 108] + [72] * 6)
        self.assertEqual(result["status"], "held")

    def test_linked_held_claims_are_distinct_from_missing_and_compete_with_reviewed_drafts(self):
        ready = self.docs[-1]
        held = deepcopy(ready)
        held["job_id"] = held["context"]["job_id"] = digest(["pending", ready["job_id"]])
        held["events"][1]["decision"] = "pending"
        held["summary"]["pending"] = 1
        held["itc"]["status"] = "held"
        next(c for c in held["itc"]["checks"] if c["key"] == "review")["ok"] = False
        held["frozen_digest"] = tmc_jobs._seal(held, held["events"])
        result = tmc_export.rollup(self.project, [held])
        slots = result["sites"][-1]["quarters"]
        self.assertEqual([q["coverage"] for q in slots], ["missing"] * 60 + ["held"] * 12)
        self.assertTrue(all(q["job_id"] == held["job_id"] for q in slots[-12:]))
        self.assertTrue(all(q["total"] is None and not q["movements"] for q in slots))
        duplicate = tmc_export.rollup(self.project, [ready, held])
        self.assertEqual((duplicate["covered_quarters"], duplicate["duplicate_quarters"]), (0, 12))
        for q in duplicate["sites"][-1]["quarters"][-12:]:
            self.assertEqual(set(q["competing_drafts"]), {ready["job_id"], held["job_id"]})
            self.assertIsNone(q["total"])
        misplaced = deepcopy(held)
        misplaced["context"]["camera_id"] = self.docs[0]["context"]["camera_id"]
        simulated = deepcopy(held)
        next(c for c in simulated["itc"]["checks"] if c["key"] == "project")["ok"] = False
        for unrelated in (misplaced, simulated):
            result = tmc_export.rollup(self.project, [ready, unrelated])
            self.assertEqual((result["covered_quarters"], result["duplicate_quarters"]), (12, 0))

    def test_unreconciled_recordings_classes_or_od_never_become_zeros(self):
        for kind in ("missing", "duplicate", "mismatched", "gap", "classes", "od", "time"):
            with self.subTest(kind=kind):
                draft = deepcopy(self.docs[-1])
                clips = draft["context"]["clips"]
                if kind == "missing":
                    clips.clear()
                elif kind == "duplicate":
                    clips.append(dict(clips[0], offset_frames=clips[0]["frames"]))
                elif kind == "mismatched":
                    clips[0]["session_id"] = "another session"
                elif kind == "gap":
                    clips[0]["offset_frames"] = 1
                elif kind == "classes":
                    draft["events"][1]["vehicle_class"] = "VAN"
                elif kind == "od":
                    draft["itc"]["od_observations"].pop()
                else:
                    draft["events"][1]["exit_time"] = "2027-01-13T17:00:30"
                draft["frozen_digest"] = tmc_jobs._seal(draft, draft["events"])
                result = tmc_export.rollup(self.project, [draft])
                self.assertEqual(result["status"], "held")
                self.assertEqual(result["covered_quarters"], 0)
                for q in result["sites"][-1]["quarters"][-12:]:
                    self.assertEqual((q["coverage"], q["total"], q["movements"]), ("held", None, []))
                self.assertEqual(len(list(tmc_export.weaving(result))), 1)

    def test_partial_period_holds_only_affected_hours_and_whole_period_peak(self):
        result = tmc_export.rollup(self.project, self.docs[:1])
        quarters = result["sites"][0]["quarters"]
        quarters[0].update(coverage="held", total=None, movements=[], job_id=None)
        rows = list(tmc_export.site_hours(result))[1:5]
        self.assertEqual([r[7] for r in rows], [None, 14, 14, None])
        self.assertIsNone(rows[3][5])
        self.assertEqual({r[4] for r in list(tmc_export.hourly_movements(result))[1:]}, {"Clock hour"})

    def test_physical_weaving_arms_combine_parallel_gates_and_blank_zero_origin(self):
        result = tmc_export.rollup(self.project, self.docs[-1:])
        q = result["sites"][-1]["quarters"][-12]
        a, b, c, d = q["movements"]
        q["movements"].append(dict(a, origin="A2", total=2, independent=2))
        c.update(total=0, independent=0)
        d.update(total=0, independent=0)
        rows = list(tmc_export.weaving(result))[1:5]
        self.assertEqual(
            [r[5:9] for r in rows],
            [
                [3, 3, 100, "complete"],
                [0, 3, 0, "complete"],
                [0, 0, None, "zero origin"],
                [0, 0, None, "zero origin"],
            ],
        )
        self.assertEqual([r[-1] for r in rows], [3, 0, 0, 0])

    def test_whole_campaign_zip_distinguishes_media_from_counts_and_checks_inventory(self):
        # The API integration test uses real downloads and media. Here only the
        # ledger and frame sources are synthetic, so both 48-shift modes fit in CI.
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            home = root / "field"
            home.mkdir()
            _project(home)
            docs = {d["job_id"]: d for d in self.docs}
            with tmc_jobs.database(home, write=True) as db:
                for job, doc in docs.items():
                    ctx = doc["context"]
                    db.execute(
                        "INSERT INTO jobs (id,camera,shift,status) VALUES (?,?,?,'frozen')",
                        (job, ctx["camera_id"], ctx["shift_id"]),
                    )
                    (home / ctx["shift_id"]).write_bytes(encode(["clip", ctx["shift_id"]]).encode())

            def ledger(home, camera, shift, job, full):
                return encode(docs[job]).encode()

            def verified(home, camera, shift, epoch, seq, sha):
                return home / shift, 274500

            def rows(z, name):
                return list(csv.DictReader(StringIO(z.read(name).decode("utf-8-sig"))))

            with (
                patch.object(tmc_jobs, "download", ledger),
                patch.object(tmc_export.desktop_review, "_verified", verified),
                patch.object(tmc_reports, "workbook", return_value=b"synthetic workbook"),
            ):
                for include in (False, True):
                    output = root / f"campaign-{include}.zip"
                    result = tmc_export.package(home, output, list(docs), include)
                    self.assertEqual(result["status"], "review" if include else "held")
                    self.assertEqual(result["count_status"], "review")
                    self.assertEqual(result["covered_quarters"], 576)
                    self.assertEqual(result["source_clips"], 48)
                    self.assertEqual(result["included_frames"], 48 * 274500 if include else 0)
                    with ZipFile(output) as z:
                        self.assertEqual(json.loads(z.read("assessment.json")), result)
                        manifest = json.loads(z.read("manifest.json"))
                        self.assertFalse(manifest["certified"])
                        self.assertEqual(manifest["footage_included"], include)
                        self.assertEqual(manifest["field_evidence_gaps"], list(tmc_itc.SITES))
                        sites = rows(z, "site-register.csv")
                        self.assertTrue(all(s["Independent classified sample"] == "missing" for s in sites))
                        self.assertEqual(
                            {s["TTM reference"] for s in sites}, {f"TMC-{i}" for i in range(1, 9)}
                        )
                        self.assertTrue(all(s["Location evidence"] and s["Camera"] for s in sites))
                        clips = rows(z, "recording-index.csv")
                        self.assertEqual(len(clips), 48)
                        self.assertEqual({c["Frozen draft"] for c in clips}, set(docs))
                        for c in clips:
                            self.assertEqual(c["Archive member"] in manifest["files"], include)
                            if include:
                                self.assertEqual(manifest["files"][c["Archive member"]], c["SHA-256"])
                        first = clips[0]["Frozen draft"]
                        self.assertEqual(len(rows(z, f"recounts/{first}/raw-events.csv")), 43)
                        counts = rows(z, "classified-movements.csv")
                        self.assertEqual(sum(int(r["Count"]) for r in counts), 2016)
                        self.assertEqual({r["Frozen draft"] for r in counts}, set(docs))
                        od = rows(z, "weaving-od.csv")
                        self.assertEqual(len(od), 576)
                        self.assertTrue(all(r["Vehicles"] == r["Independent vehicles"] for r in od))
                        hours = rows(z, "site-hours.csv")
                        self.assertEqual(len(hours), 192)
                        self.assertTrue(all(r["Vehicles"] == "14" for r in hours))
                        peaks = [r for r in hours if r["Window"] == "Peak hour"]
                        self.assertEqual(len(peaks), 48)
                        self.assertEqual(
                            [r["Dubai start"] for r in peaks], [r["Dubai start"] for r in hours[::4]]
                        )
                        hourly = rows(z, "hourly-movements.csv")
                        self.assertEqual(
                            sum(int(r["Count"]) for r in hourly if r["Window"] == "Clock hour"), 2016
                        )
                with patch.object(tmc_export.desktop_review, "_verified", return_value=(home, 1)):
                    bad = root / "broken.zip"
                    with self.assertRaisesRegex(NotReady, "frame inventory"):
                        tmc_export.package(home, bad, [first], True)
                    self.assertFalse(bad.exists())
                with patch.object(tmc_jobs, "download", side_effect=NotReady("Stale recording.")):
                    with self.assertRaises(NotReady) as stale:
                        tmc_export.package(home, bad, [first], False)
                    for label in (first, clips[0]["Camera"], clips[0]["Shift"], "Stale recording."):
                        self.assertIn(label, str(stale.exception))
                    self.assertFalse(bad.exists())


class TmcShiftSafeguards(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        self.project, self.config = _project(self.home)
        self.site, self.camera = self.project.sites[-2], self.config.cameras[-2]
        self.window = next(clock_windows(self.project, self.site, self.camera))
        self.doc = _shift(self.home, self.site, self.camera, self.window)

    def recheck(self, *issues):
        (self.home / "hsr.json").write_text(self.project.model_dump_json(), encoding="utf-8")
        (self.home / "cameras.json").write_text(self.config.model_dump_json(), encoding="utf-8")
        result = tmc_itc.assessment(
            self.home, self.doc, self.doc["events"], _source(self.camera, self.window)
        )
        failures = {c["key"] for c in result["checks"] if not c["ok"]}
        self.assertTrue(set(issues) <= failures, failures)
        self.assertEqual(result["status"], "held" if issues else "review")
        return result

    def test_both_paired_sites_require_consistent_coordinates_and_crs(self):
        for prefix in ("F02", "F09"):
            first, second = [s for s in self.project.sites if s.id.startswith(prefix)]
            self.assertFalse(tmc_itc.location_issue(self.project, first))
            second.tmc_point.crs = "different test grid"
            self.assertTrue(tmc_itc.location_issue(self.project, first))
            second.tmc_point.crs = first.tmc_point.crs
            second.latitude, second.longitude = first.latitude, first.longitude
            self.assertTrue(tmc_itc.location_issue(self.project, first))
            second.latitude = second.longitude = None
            self.assertTrue(tmc_itc.location_issue(self.project, first))

    def test_relabeling_sample_geometry_and_unapproved_arms_are_rejected(self):
        sample = self.camera.model_copy(update={"movement": example_geometry("OD")})
        sample.movement["routes"][0]["turn"] = "New name"
        self.assertFalse(tmc_itc._layout(validate_plan(sample.movement), sample, self.site))
        self.doc["plan"]["gates"][0]["arm"] = "Merged"
        self.assertEqual(self.recheck("layout")["covered_quarters"], 0)

    def test_uncertainty_removes_both_neighboring_quarters(self):
        # 10 ms inside the next quarter with 20 ms of timestamp uncertainty.
        event = self.doc["events"][4]
        exit_at = self.window.start + timedelta(minutes=15, milliseconds=10)
        event.update(
            entry_us=1_044_010_000,
            exit_us=1_050_010_000,
            exit_time=exit_at.isoformat(),
            entry_time=(exit_at - timedelta(seconds=6)).isoformat(),
        )
        self.doc["summary"] = tmc_reports.summary(self.doc["plan"], self.doc["events"], self.doc["context"])
        check = self.recheck("clock", "coverage")
        self.assertEqual(check["covered_quarters"], 10)
        self.assertEqual(check["eligible_starts"][0], (self.window.start + timedelta(minutes=30)).isoformat())

    def test_holiday_or_unconfirmed_calendar_removes_schedule(self):
        self.project.calendar_confirmed = False
        self.assertEqual(self.recheck("calendar")["covered_quarters"], 0)
        self.project.calendar_confirmed = True
        self.project.holidays = [self.window.start.date()]
        self.assertEqual(self.recheck("calendar")["covered_quarters"], 0)

    def test_changed_od_count_or_missing_reference_cannot_clear(self):
        first = self.project.od_review[0]
        self.assertEqual(first.location_id, self.site.id)
        first.count += 1
        self.recheck("od", "frozen")
        self.project.od_review.pop(0)
        self.recheck("od", "frozen")

    def test_frozen_record_binds_relevant_log_only(self):
        self.project.itc.field_logs[0].reference = "unrelated location"
        self.recheck()
        log = next(r for r in self.project.itc.field_logs if r.location_id == self.site.id)
        log.reference = "replacement evidence"
        self.assertEqual(self.recheck("frozen")["covered_quarters"], 0)


if __name__ == "__main__":
    unittest.main()
