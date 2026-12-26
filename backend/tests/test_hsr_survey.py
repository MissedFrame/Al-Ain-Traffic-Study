"""Survey calendar, operator overrides and closed evidence, in disposable field homes."""

from datetime import date, datetime, timedelta
import hashlib
from io import BytesIO
import json
import runpy
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

from fastapi import FastAPI
from fastapi.testclient import TestClient

from traffic_api.field_api import field_router
from traffic_api.field_store import FieldStore, Command
from traffic_api.hsr_project import DUBAI, QUARTER, Project, template, quarter, load_plan, clock_windows
from traffic_api.hsr_survey import coverage
from traffic_api.hsr_schedule import advance, append_clock_check, armed, change, deadlines
from traffic_api.main import require_local_camera_origin, require_camera_control

HSR = "/api/field/hsr"


class SurveyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.plan, self.config = template(date(2027, 1, 11))
        self.plan.sites = [self.plan.sites[0], self.plan.sites[2]]
        self.plan.pilot_start = quarter(datetime.now(DUBAI))
        self.plan.pilot_quarters = 2
        self.plan.calendar_confirmed = True
        self.config.cameras = self.config.cameras[:1]
        self.config.reserve_gib = 1
        self.spec = self.config.cameras[0]
        self.spec.clock_offset_ms = 100
        self.spec.sync_uncertainty_ms = 5
        self.spec.sync_checked_at = self.plan.pilot_start.isoformat()
        self.spec.calibration_id = "Test"
        self.spec.main = "rtsp://operator:private@192.168.5.1/main"
        self.save()
        self.store = FieldStore(self.home)
        self.store.initialize(self.config)
        self.store.publish({"cam01": dict(camera_id="cam01", state="stopped", analysis={})})
        (self.home / "recordings").mkdir()
        app = FastAPI()
        app.include_router(field_router(self.home, require_local_camera_origin, require_camera_control))
        self.client = TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 44441))
        self.addCleanup(self.client.close)

    def save(self):
        (self.home / "hsr.json").write_text(self.plan.model_dump_json())
        (self.home / "cameras.json").write_text(self.config.model_dump_json())

    def arm(self, enabled=True):
        return self.client.post(HSR + "/schedule", json={"enabled": enabled})

    def test_scope_and_calendar(self):
        plan, _ = template(date(2027, 1, 11))
        self.assertTrue(plan.full_scope)
        self.assertEqual(sum(len(list(plan.quarters(s))) for s in plan.sites if not s.camera_id), 14784)
        self.assertEqual(sum(len(list(plan.quarters(s))) for s in plan.sites if s.camera_id), 576)
        self.assertEqual([a.hour for a, b in plan.windows(plan.sites[0])], [6, 12, 17] * 2)
        self.assertEqual(sum(s.kind == "OD" for s in plan.sites), 2)
        plan.adr_weekend = [date(2027, 1, 16)]
        with self.assertRaises(ValueError):
            Project.model_validate_json(plan.model_dump_json())
        plan.weekend_reference = "Approved example"
        plan = Project.model_validate_json(plan.model_dump_json())
        self.assertEqual(len(list(plan.quarters(plan.sites[1]))), 108)
        self.assertEqual(len(list(plan.quarters(plan.sites[-1]))), 72)
        plan.tmc_tuesday = date(2027, 1, 13)
        with self.assertRaises(ValueError):
            Project.model_validate_json(plan.model_dump_json())

    def test_coverage_boundaries(self):
        self.assertEqual(coverage([]), "missing")
        self.assertEqual(coverage([(0, 450, False), (450, 900, False)]), "complete")
        for spans in (
            [(0, 1, False)],
            [(0, 900, True)],
            [(0, 451, False), (450, 900, False)],
            [(0, 449, False), (450, 900, False)],
        ):
            self.assertEqual(coverage(spans), "partial")

    def test_invalid_clock_and_calendar_block_arming(self):
        self.spec.sync_uncertainty_ms = 101
        self.assertTrue(self.plan.problems(self.config))
        self.spec.sync_uncertainty_ms = 5
        self.spec.sync_checked_at = (self.plan.pilot_start - timedelta(days=5)).isoformat()
        self.assertTrue(self.plan.problems(self.config))
        self.spec.sync_checked_at = self.plan.pilot_start.isoformat()
        self.plan.holidays = [self.plan.pilot_start.date()]
        self.save()
        self.assertEqual(self.arm().status_code, 409)
        self.plan.holidays = []
        self.plan.calendar_confirmed = False
        self.save()
        self.assertFalse(self.client.get(HSR).json()["schedule_ready"])

    def test_upcoming_windows_require_an_armed_valid_plan(self):
        from traffic_api.hsr_schedule import deadlines
        cid, opening, _ = next(iter(deadlines(self.plan, self.config)))
        planned = set()
        advance(self.store, self.config, opening - 1, upcoming=planned)
        self.assertFalse(planned)
        self.assertEqual(self.arm().status_code, 200)
        advance(self.store, self.config, opening - 91, upcoming=planned)
        self.assertFalse(planned)
        advance(self.store, self.config, opening - 90, upcoming=planned)
        self.assertIn(cid, planned)
        self.assertFalse(self.store.wanted()[cid]["enabled"])

    def test_manual_cancel_disarm_restart_and_duplicate_ticks(self):
        self.assertEqual(self.arm().status_code, 200)
        now = time.time()
        advance(self.store, self.config, now)
        first = self.store.wanted()["cam01"]
        self.assertGreater(first["until"], now)
        self.assertEqual(first["action"], "record_analyze")
        advance(self.store, self.config, now + 1)
        self.assertEqual(self.store.wanted()["cam01"]["shift_id"], first["shift_id"])
        self.store.control(self.config, Command(camera_id="cam01", action="stop"))
        advance(self.store, self.config, now + 2)
        self.assertFalse(self.store.wanted()["cam01"]["until"])
        self.store.control(self.config, Command(camera_id="cam01", action="record"))
        self.arm(False)
        self.assertGreater(self.store.wanted()["cam01"]["until"], now)
        self.arm()
        self.store.initialize(self.config)
        self.assertFalse(self.client.get(HSR).json()["scheduler_enabled"])

    def test_storage_rollback_and_configuration_change(self):
        self.arm()
        with patch("traffic_api.field_service.ensure_capacity", side_effect=ValueError):
            with self.assertRaises(ValueError):
                advance(self.store, self.config, time.time())
        self.assertFalse(self.store.wanted()["cam01"]["until"])
        advance(self.store, self.config, time.time())
        self.assertTrue(self.store.wanted()["cam01"]["until"])
        self.plan.name = "Changed"
        self.save()
        advance(self.store, self.config, time.time())
        self.assertFalse(self.store.wanted()["cam01"]["until"])
        self.assertFalse(self.client.get(HSR).json()["scheduler_enabled"])

    def test_tube_upload_direction_zero_and_duplicate(self):
        site = self.plan.sites[1]
        header = "link_id,start_local,direction,vehicle_class,count\n"
        body = dict(
            site_id=site.id, filename="test.csv", csv=header + "".join(
                f"{site.id},2027-01-11 00:00,forward,{code},0\n" for code in self.plan.mapping.tube_classes
            )
        )
        for duplicate in (False, True):
            res = self.client.post(HSR + "/tubes", json=body)
            self.assertEqual(res.status_code, 200, res.text)
            self.assertEqual(res.json()["duplicate"], duplicate)
        for invalid in ("wrong", self.plan.sites[0].id):
            self.assertEqual(
                self.client.post(HSR + "/tubes", json=dict(body, site_id=invalid)).status_code, 422
            )
        self.assertEqual(self.client.get(HSR).json()["sites"][1]["partial"], 1)
        body["csv"] = body["csv"].replace("forward", "reverse")
        self.client.post(HSR + "/tubes", json=body)
        self.assertEqual(self.client.get(HSR).json()["sites"][1]["complete"], 1)

    def test_active_capture_hides_export_and_review_race_aborts(self):
        from traffic_api import hsr_survey

        self.evidence()
        self.store.control(self.config, Command(camera_id="cam01", action="record"))
        self.assertFalse(self.client.get(HSR).json()["can_export"])
        self.assertEqual(self.client.get(HSR + "/package").status_code, 409)
        self.store.control(self.config, Command(camera_id="cam01", action="stop"))
        initial = hsr_survey.build_package

        def concurrent_review(*args, **kwargs):
            download = initial(*args, **kwargs)
            label = dict(
                shift_id=self.shift, session_id=self.sid, track_id=1, revision=0, label="HV", reviewer="QA"
            )
            from traffic_api.field_export import save_label, Decision

            save_label(self.home, "cam01", Decision(**label))
            return download

        with patch.object(hsr_survey, "build_package", side_effect=concurrent_review):
            self.assertEqual(self.client.get(HSR + "/package").status_code, 409)
        self.assertEqual(self.client.get(HSR + "/package").status_code, 200)

    def test_indexed_export_hashes_originals_keeps_video_blocker_and_can_be_reverified(self):
        path = self.evidence()
        stamp = path.stat().st_mtime_ns
        response = self.client.get(HSR + "/package?index=true")
        self.assertEqual(response.status_code, 200, response.content[:240])
        self.assertIn("HSR-video-index.zip", response.headers["Content-Disposition"])
        with ZipFile(BytesIO(response.content)) as z:
            self.assertFalse(any(s.endswith(".mp4") for s in z.namelist()))
            manifest = json.loads(z.read("manifest.json"))
            self.assertEqual(manifest["raw_video_files"], 0)
            self.assertEqual(manifest["itc_format_version"], 2)
            self.assertIn("Raw movements.csv", z.namelist())
            index = manifest["video_index"]
            self.assertEqual(index["files"], 1)
            self.assertEqual(index["size_bytes"], len(b"demo"))
            self.assertFalse(index["includes_video"])
            row = json.loads(z.read(index["member"]))
            self.assertEqual(row["file"], path.relative_to(self.home / "recordings").as_posix())
            self.assertEqual(row["sha256"], hashlib.sha256(b"demo").hexdigest())
            self.assertIn("video", json.loads(z.read("submission-check.json"))["blockers"])
        self.assertEqual(path.stat().st_mtime_ns, stamp)
        self.assertEqual(path.read_bytes(), b"demo")
        draft = self.home / "index.zip"
        draft.write_bytes(response.content)
        verify = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/hsr-survey.py"))["verify"]
        self.assertFalse(verify(draft)["originals_rechecked"])
        self.assertTrue(verify(draft, recordings=self.home / "recordings")["originals_rechecked"])
        self.assertIn("video", verify(draft, assessment=True)["blockers"])
        path.write_bytes(b"oops")
        with self.assertRaisesRegex(ValueError, "checksum"):
            verify(draft, recordings=self.home / "recordings")
        self.assertEqual(self.client.get(HSR + "/package?index=true").status_code, 409)

    def test_verified_index_requires_real_sources_idle_capture_and_one_mode(self):
        url = HSR + "/package?index=true"
        self.assertEqual(self.client.get(url).status_code, 409)
        self.evidence()
        self.assertEqual(self.client.get(url + "&media=true").status_code, 409)
        self.store.control(self.config, Command(camera_id="cam01", action="record"))
        self.assertEqual(self.client.get(url).status_code, 409)
        self.store.control(self.config, Command(camera_id="cam01", action="stop"))
        with patch("traffic_api.hsr_survey.INDEX_ZIP_LIMIT", 1):
            self.assertEqual(self.client.get(url).status_code, 409)
        with patch("traffic_api.hsr_package.INDEX_ZIP_LIMIT", 40):
            self.assertEqual(self.client.get(url).status_code, 409)
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_video_index_rejects_changed_sources_and_untrusted_member_paths(self):
        from traffic_api import hsr_survey, hsr_video_index
        path = self.evidence()
        original = hsr_survey.build_package

        def replace_after_hash(*args, **kwargs):
            stream = original(*args, **kwargs)
            path.write_bytes(b"modified")
            return stream

        with patch.object(hsr_survey, "build_package", side_effect=replace_after_hash):
            self.assertEqual(self.client.get(HSR + "/package?index=true").status_code, 409)
        row = dict(file=path.relative_to(self.home / "recordings").as_posix(),
                   camera_id="cam01", epoch=path.parent.name, sequence=0, size_bytes=8,
                   sha256=hashlib.sha256(b"modified").hexdigest())
        for changes in ({"file": "../outside.mp4"}, {"camera_id": ".."}, {"epoch": "outside"},
                        {"sequence": -1}, {"size_bytes": 0}, {"sha256": "invalid"}):
            data = BytesIO(json.dumps({**row, **changes}).encode())
            with self.assertRaises(ValueError):
                hsr_video_index.scan(data, self.home / "recordings")
        for data in [b"\n".join([json.dumps(row).encode()]*2), b"x" * 65537]:
            with self.assertRaises(ValueError):
                hsr_video_index.scan(BytesIO(data))

    def test_index_permission_and_audit_subject(self):
        from traffic_api.desktop_access import DesktopAccess, AccessMiddleware
        self.evidence()
        with patch("traffic_api.desktop_access.windows_identity", return_value=("S-1-5-21-1-2-3-1001", "QA")):
            access = DesktopAccess(self.home / "accounts", self.home)
        app = FastAPI()
        app.add_middleware(AccessMiddleware, access=access)
        app.include_router(access.router())
        app.include_router(field_router(self.home, lambda: None, lambda: None))
        with TestClient(app) as client:
            self.assertEqual(client.get(HSR + "/package?index=true").status_code, 200)
            events = client.get("/api/desktop/access/audit").json()["items"]
        self.assertTrue(any(e["action"] == "export.survey" and e["outcome"] == "success"
                            and e["subject"] == "video-index" for e in events))

    def test_owner_only(self):
        for endpoint in ("", "/package"):
            response = self.client.get(HSR + endpoint, headers={"Origin": "https://example.com"})
            self.assertIn(response.status_code, (400, 403))
        self.assertEqual(self.client.post(HSR + "/schedule", json=dict(enabled="yes")).status_code, 422)

    def test_evidence_form_is_private_disarmed_and_revision_checked(self):
        url = HSR + "/evidence"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"operator:private", response.content)
        self.assertIn("attachment", response.headers["content-disposition"])
        self.assertIn(self.client.get(url, headers={"Origin": "https://other.example"}).status_code,
                      (400, 403))
        data = response.json()
        data["itc"]["firm_reference"] = "SURVEY-TEST"
        body = {"content": json.dumps(data)}
        self.assertEqual(self.arm().status_code, 200)
        self.assertFalse(self.client.get(HSR).json()["can_export"])
        self.assertEqual(self.client.post(url, json=body).status_code, 422)
        self.assertEqual(self.arm(False).status_code, 200)
        updated = self.client.post(url, json=body)
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(self.client.get(url).json()["itc"]["firm_reference"], "SURVEY-TEST")
        self.assertEqual(self.client.post(url, json=body).status_code, 422)
        status = self.client.get(HSR).json()
        self.assertFalse(status["mapping_verified"])
        self.assertEqual(status["classification_scheme"], "Detailed")
        self.assertNotIn("firm_reference", status["submission"]["blockers"])
        self.assertIn("authority", status["submission"]["blockers"])

    def _weekend_plan(self):
        self.plan.pilot_start = None
        self.plan.adr_weekend = [date(2027, 1, 16)]
        self.plan.weekend_reference = "Approved test hours"
        self.spec.sync_checked_at = "2027-01-12T05:30:00+04:00"
        self.spec.max_mbps = 0.5
        self.save()
        self.store.initialize(self.config)
        return dict(camera_id="cam01", sync_checked_at="2027-01-16T05:30:00+04:00",
                    clock_offset_ms=-200, sync_uncertainty_ms=12, reference="weekend-log")

    def test_rearm_weekend_with_new_check_and_unchanged_camera(self):
        check = self._weekend_plan()
        original = (self.home / "cameras.json").read_bytes()
        windows = list(deadlines(self.plan, self.config))
        self.assertEqual(len(windows), 9)
        self.assertEqual(windows[0][2] - windows[0][1], 10980)
        def heartbeat(now):
            with self.store.db() as db:
                db.execute("UPDATE service SET updated=? WHERE id=1", (now,))

        now = windows[0][1] - 60
        heartbeat(now)
        change(self.home, True, now)
        advance(self.store, self.config, windows[0][1])
        self.assertEqual(self.store.wanted()["cam01"]["until"], windows[0][2])
        with self.assertRaisesRegex(ValueError, "Disarm"):
            append_clock_check(self.home, check, windows[6][1] - 60)
        self.assertTrue(advance(self.store, self.config, windows[5][2] + 1))
        with self.store.db() as db:
            self.assertFalse(armed(db))
        now = windows[6][1] - 60
        heartbeat(now)
        with self.assertRaisesRegex(ValueError, "clock"):
            change(self.home, True, now)
        append_clock_check(self.home, check, now)
        updated, config = load_plan(self.home)
        self.assertFalse(updated.problems(config))
        self.assertEqual((self.home / "cameras.json").read_bytes(), original)
        corrected = list(deadlines(updated, config))
        self.assertEqual(corrected[:6], windows[:6])
        self.assertAlmostEqual(corrected[6][1] - windows[6][1], .3, places=5)
        change(self.home, True, now)
        advance(self.store, config, windows[6][1])
        self.assertFalse(self.store.wanted()["cam01"]["until"])
        advance(self.store, config, corrected[6][1])
        self.assertEqual(self.store.wanted()["cam01"]["until"], corrected[6][2])
        change(self.home, False, corrected[6][1] + 1)
        # An offline edit cannot reinterpret an already scheduled recording.
        updated.clock_checks[0].clock_offset_ms += 1
        (self.home / "hsr.json").write_text(updated.model_dump_json())
        info = self.client.get(HSR).json()
        self.assertFalse(info["can_export"])
        self.assertIn("clock plan", " ".join(info["sites"][0]["issues"]))

    def test_clock_append_rejects_retroactive_future_and_concurrent_edits(self):
        check = self._weekend_plan()
        path = self.home / "hsr.json"
        original = path.read_bytes()
        now = datetime(2027, 1, 16, 5, 40, tzinfo=DUBAI).timestamp()
        for changes in (dict(sync_checked_at="2027-01-12T05:40:00+04:00"),
                        dict(sync_checked_at="2027-01-16T05:41:00+04:00"),
                        dict(sync_uncertainty_ms=101), dict(camera_id="cam02")):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                append_clock_check(self.home, {**check, **changes}, now)
            self.assertEqual(path.read_bytes(), original)
        with patch("traffic_api.hsr_schedule.load_plan",
                   side_effect=[(self.plan, self.config), (self.plan.model_copy(update={"name": "Edited"}), self.config)]):
            with self.assertRaisesRegex(ValueError, "changed"):
                append_clock_check(self.home, check, now)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(self.client.post(HSR + "/clock-check", json=dict(check, sync_checked_at="2027-01-16")).status_code, 422)

    def test_event_and_segment_clocks_use_the_selected_measurement(self):
        check = self._weekend_plan()
        now = datetime(2027, 1, 16, 5, 40, tzinfo=DUBAI).timestamp()
        append_clock_check(self.home, check, now)
        plan, config = load_plan(self.home)
        periods = list(clock_windows(plan, plan.sites[0], self.spec))
        for i in (0, 6):
            self.evidence(periods[i].start + QUARTER - timedelta(seconds=1))
        response = self.client.get(HSR + "/package")
        self.assertEqual(response.status_code, 200)
        with ZipFile(BytesIO(response.content)) as z:
            events = [json.loads(line)["event"] for line in z.read("raw/video-events.ndjson").splitlines()]
            clips = [json.loads(line) for line in z.read("handover/segments.ndjson").splitlines()]
            self.assertEqual([e["clock_offset_ms"] for e in events], [100, -200])
            self.assertEqual([e["sync_uncertainty_ms"] for e in events], [5, 12])
            self.assertEqual([e["uncertain_quarter"] for e in events], [True, False])
            self.assertEqual(events[0]["start_local"], (periods[0].start + QUARTER).isoformat())
            self.assertEqual(events[1]["start_local"], periods[6].start.isoformat())
            self.assertEqual(clips[1]["clock_reference"], "weekend-log")
            self.assertEqual(datetime.fromisoformat(clips[1]["start_local"]),
                             periods[6].start + QUARTER - timedelta(seconds=1.2))

    def test_mapping_reference_is_distinct_from_counter_evidence(self):
        self.plan.pilot_start = None
        self.plan.mapping.tube_classes = {"A": "LV", "B": "LV"}
        self.plan.mapping.approval_reference = "test crosswalk"
        self.save()
        status = self.client.get(HSR).json()
        self.assertTrue(status["mapping_reference_entered"])
        self.assertFalse(status["mapping_observations_checked"])
        self.assertFalse(status["mapping_verified"])
        site = self.plan.sites[1]
        for code in ("A", "B"):
            payload = dict(site_id=site.id, filename=f"{code}.csv",
                           csv="link_id,start_local,direction,vehicle_class,count\n"
                               f"{site.id},2027-01-11 00:00,forward,{code},0\n")
            self.assertEqual(self.client.post(HSR + "/tubes", json=payload).status_code, 200)
            status = self.client.get(HSR).json()
            self.assertEqual(status["mapping_observations_checked"], code == "B")
            self.assertFalse(status["mapping_verified"], "Matched codes cannot establish external approval")
            self.assertFalse(status["submission"]["certified"])

    def test_first_exit_quarter_requires_continuous_entry_footage(self):
        source = self.plan.pilot_start - timedelta(milliseconds=self.spec.clock_offset_ms)
        self.evidence(start=source)
        with self.store.db() as db:
            db.execute("UPDATE segments SET seconds=900")
        report = self.client.get(HSR).json()["sites"][0]
        self.assertEqual((report["complete"], report["partial"]), (0, 1))
        self.assertIn("entry footage", " ".join(report["issues"]))
        with self.store.db() as db:
            db.execute("UPDATE segments SET started=?, seconds=1020",
                       ((source - timedelta(seconds=120)).isoformat(),))
        report = self.client.get(HSR).json()["sites"][0]
        self.assertEqual((report["complete"], report["partial"]), (1, 0))

    def evidence(self, start=None):
        self.shift = str(uuid4())
        self.sid = str(uuid4())
        epoch = str(uuid4())
        start = start or self.plan.pilot_start + QUARTER - timedelta(seconds=1)
        path = self.home / "recordings" / "cam01" / epoch / "segment-000000000.mp4"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"demo")
        self.store.add(
            self.spec,
            dict(
                epoch=epoch,
                sequence=0,
                path=path,
                sha256=hashlib.sha256(b"demo").hexdigest(),
                duration_seconds=2,
                started_at=start.isoformat(),
                shift_id=self.shift,
            ),
        )
        row = self.store.next_segment("cam01")
        self.result = dict(
            camera_id="cam01",
            epoch=epoch,
            sequence=0,
            session_id=self.sid,
            session_started_at=start.isoformat(),
            frames=50,
            session_frames=50,
            tracks=1,
            counts={"LV": 1},
            crossings=0,
            events=[],
            movement_config=self.spec.movement,
            clock_offset_ms=100,
            sync_checked_at=self.spec.sync_checked_at,
            sync_uncertainty_ms=5,
            calibration_id="Test",
            gate_events=[],
            movement_quality={},
            movements=[
                dict(
                    track_id=1,
                    movement_index=1,
                    entry_elapsed_us=200000,
                    exit_elapsed_us=900000,
                    origin="A",
                    destination="B",
                    turn="Through",
                    study_class="LV",
                )
            ],
            tracks_detail=[
                dict(
                    track_id=1,
                    study_class="LV",
                    first_frame=1,
                    last_frame=45,
                    reason="supported",
                    supporting_views=8,
                )
            ],
        )
        self.store.finish(row, result=self.result)
        return path

    def test_upgraded_implicit_profile_rebinds_evidence_without_changing_explicit_settings(self):
        self.evidence()
        serial = self.config.model_copy(update=dict(requests=1, capacity_profile=False, compact_prepare=False))
        recorded = dict(requests=1, batch_size=1, crossing_review=False)
        self.result.update(profile=recorded, session_uvh_samples=1, movement_counts=dict(LV=1))
        with self.store.db() as db:
            db.execute("UPDATE service SET config=?", (serial.fingerprint,))
            db.execute("UPDATE segments SET result=?", (json.dumps(self.result),))
        self.assertFalse(self.client.get("/api/field").json()["online"])
        self.assertEqual(self.arm().status_code, 409)
        self.assertEqual(self.client.get(HSR + "/package").status_code, 409)
        self.store.offline()
        self.assertEqual(self.client.get(HSR + "/package").status_code, 409)
        (self.home / "cameras.json").write_text(
            self.config.model_dump_json(exclude={"requests", "capacity_profile", "compact_prepare", "detector_backend"})
        )
        self.assertTrue(self.client.get(HSR).json()["can_export"])
        self.assertEqual(self.client.get(HSR + "/package").status_code, 200)
        old = self.client.get("/api/field").json()["cameras"][0]["analysis"]
        self.assertEqual((old["requests"], old["capacity_profile"], old["compact_prepare"]), (1, False, False))
        # An explicit profile change requires a service restart to adopt.
        self.save()
        self.assertEqual(self.client.get(HSR + "/package").status_code, 409)
        self.store.initialize(self.config)
        analysis = self.store.analysis("cam01")
        self.assertEqual(analysis["latest_result_profile"], recorded)
        self.assertEqual(analysis["requests"], 3)
        self.assertEqual(self.client.get(HSR + "/package").status_code, 200)

    def test_corrected_quarter_manual_review_credential_redaction_and_integrity(self):
        path = self.evidence()
        endpoint = "/api/field/cam01/review"
        page = self.client.get(endpoint, params={"shift_id": self.shift}).json()
        self.assertEqual(page["items"][0]["movements"], 1)
        label = dict(
            shift_id=self.shift, session_id=self.sid, track_id=1, revision=0, label="HV", reviewer="Tester"
        )
        self.assertEqual(self.client.post(endpoint, json=label).status_code, 200)
        self.assertEqual(self.client.post(endpoint, json=label).status_code, 409)
        result = self.client.get(HSR + "/package?media=true")
        self.assertEqual(result.status_code, 200, result.text if result.status_code != 200 else "")
        with ZipFile(BytesIO(result.content)) as z:
            self.assertIsNone(z.testzip())
            item = json.loads(z.read("raw/video-events.ndjson"))["event"]
            self.assertTrue(item["uncertain_quarter"])
            self.assertEqual(item["start_local"], (self.plan.pilot_start + QUARTER).isoformat())
            # A legacy HV decision remains in the audit but cannot supply a detailed truck class.
            self.assertEqual((item["auto"], item["manual"], item["study_class"], item["revision"]),
                             ("LV", "HV", "UNKNOWN", 1))
            self.assertEqual(json.loads(z.read("manifest.json"))["raw_video_files"], 1)
            self.assertFalse(any(b"operator:private" in z.read(n) for n in z.namelist()))
        path.write_bytes(b"edit")
        self.assertEqual(self.client.get(HSR + "/package?media=true").status_code, 409)

    def test_three_wheeler_review_across_video_schemes(self):
        self.evidence()
        response = self.client.post("/api/field/cam01/review", json=dict(
            shift_id=self.shift, session_id=self.sid, track_id=1, revision=0, label="3W", reviewer="Tester"
        ))
        self.assertEqual(response.status_code, 200, response.text)
        legacy = {k: k for k in ("LV", "MV", "HV", "MC", "UNKNOWN")}
        detailed = self.plan.mapping.video_classes
        for mapping, expected in ((detailed, "UNKNOWN"), (legacy, "UNKNOWN"), ({**legacy, "3W": "3W"}, "3W")):
            with self.subTest(expected=expected, mapping=mapping):
                self.plan.mapping.video_classes = mapping
                self.save()
                self.assertEqual(load_plan(self.home)[0].mapping.video_classes, mapping)
                result = self.client.get(HSR + "/package?index=true")
                self.assertEqual(result.status_code, 200, result.content[:200])
                with ZipFile(BytesIO(result.content)) as z:
                    item = json.loads(z.read("raw/video-events.ndjson"))["event"]
                    self.assertEqual((item["manual"], item["study_class"]), ("3W", expected))
                    issues = json.loads(z.read("quality.json"))["issues"]
                    self.assertEqual(issues.get("unmapped_three_wheeler_events", 0), int(expected == "UNKNOWN"))
                verify = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/hsr-survey.py"))["verify"]
                report = verify(BytesIO(result.content), assessment=True)
                self.assertEqual(report["evidence_totals"]["TMC"]["unknown"], int(expected == "UNKNOWN"))

    def test_missing_geometry_and_duplicate_movements_block_export(self):
        self.evidence()
        self.result["movements"] *= 2
        with self.store.db() as db:
            db.execute("UPDATE segments SET result=?", (json.dumps(self.result),))
        self.assertEqual(self.client.get(HSR + "/package").status_code, 409)
        self.spec.movement = None
        self.save()
        self.assertFalse(self.client.get(HSR).json()["can_export"])
