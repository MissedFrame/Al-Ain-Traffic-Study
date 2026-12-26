"""End-to-end closed-shift tests through the actual desktop permissions middleware."""

from io import BytesIO
import json
import time
from threading import Event
import unittest
from unittest.mock import patch
from uuid import uuid4
import zipfile

from fastapi import FastAPI
from fastapi.testclient import TestClient
from traffic_api.desktop_access import AccessMiddleware
from traffic_api.tmc_api import tmc_router
from traffic_api import tmc_jobs
from vision.field_geometry import FrameGeometry
import test_desktop_access as roles
import test_field_export as field


def plan():
    return dict(
        kind="turning",
        gates=[
            dict(name="N", line=[0.1, 0.3, 0.9, 0.3], enter_direction="negative_to_positive", role="entry"),
            dict(name="S", line=[0.1, 0.7, 0.9, 0.7], enter_direction="positive_to_negative", role="exit"),
        ],
        routes=[dict(origin="N", destination="S", turn="Through")],
    )


class TmcIntegration(unittest.TestCase):
    def setUp(self):
        self.field = field.FieldExportTests()
        self.field.setUp()
        self.addCleanup(self.field.doCleanups)
        self.field.fixture()
        self.home = self.field.home
        self.scope = self.field.query
        self.access = roles.registry(self.home)
        self.client = self.desk(self.access)
        self.pts = self.enterContext(
            patch("traffic_api.desktop_overlay._timeline", return_value=[0, 500000, 1000000, 1500000])
        )
        self.geometry()

    def desk(self, access):
        app = FastAPI()
        app.add_middleware(AccessMiddleware, access=access)
        app.include_router(tmc_router(self.home, access))
        app.include_router(access.router())
        return self.enterContext(TestClient(app))

    def geometry(self, ys=(0.2, 0.25, 0.35, 0.4, 0.6, 0.65, 0.75, 0.8), sparse=False):
        with self.field.store.db() as db:
            for seq in range(2):
                (raw,) = db.execute("SELECT result FROM segments WHERE seq=?", (seq,)).fetchone()
                r = json.loads(raw)
                r.update(frames=4, session_frames=4 * (seq + 1))
                r["tracks_detail"][0].update(last_frame=r["session_frames"])
                r.pop("frame_geometry", None)
                if not sparse:
                    g = FrameGeometry(4 * seq + 1)
                    for i in range(seq * 4, seq * 4 + 4):
                        y = ys[i]
                        g.append(i * 500000, [(1, [0.48, y - 0.05, 0.52, y])])
                    r.update(g.export())
                db.execute("UPDATE segments SET result=? WHERE seq=?", (json.dumps(r), seq))

    def call(self, path, body=None, code=200, client=None, **params):
        response = (client or self.client).request(
            "GET" if body is None else "POST",
            "/api/field/cam01/tmc/" + path,
            params={**self.scope, **params},
            json=body,
        )
        self.assertEqual(response.status_code, code, str(response.content[:400]))
        if code == 200 and path.endswith("/export"):
            return response.content
        return response.json()

    def prepare(self):
        src = self.call("source")
        return dict(source_id=src["source_id"], plan=plan(), sensitivity=True)

    def run_job(self, data=None, expected="review"):
        data = data or self.prepare()
        job = self.call("jobs", data)
        self.path = "jobs/" + job["job_id"]
        return self.wait_job(self.path, expected)

    def wait_job(self, path, expected="review"):
        for _ in range(200):
            status = self.call(path)
            if status["status"] != "running":
                break
            time.sleep(0.02)
        self.assertEqual(status["status"], expected, status.get("error"))
        return status

    def test_evidence_filters_are_scoped_and_survive_review(self):
        original = tmc_jobs.recount

        def with_evidence(*args, **kwargs):
            events, quality, context = original(*args, **kwargs)
            events[0].update(recovered="entry", class_proposal="CAR", field_vehicle_class="UNKNOWN")
            return events, quality, context

        with patch.object(tmc_jobs, "recount", side_effect=with_evidence):
            self.run_job()
        path = self.path + "/events"
        for mode in ("recovered", "proposed"):
            self.assertEqual(self.call(path, filter=mode, route_id="R002")["total"], 0)
            (event,) = self.call(path, filter=mode)["items"]
        self.call(
            self.path + "/decisions",
            dict(event_id=event["id"], revision=0, decision="reject", note="Occluded endpoint"),
        )
        for mode in ("recovered", "proposed"):
            (item,) = self.call(path, filter=mode)["items"]
            self.assertEqual(item["decision"], "reject")

    def test_uncertain_lane_filter_is_scoped_to_held_pairs(self):
        original = tmc_jobs.recount

        def with_hold(*args, **kwargs):
            events, quality, context = original(*args, **kwargs)
            events[0].update(kind="exception", reason="ambiguous_lane_assignment", lane_boundary="both")
            return events, quality, context

        with patch.object(tmc_jobs, "recount", side_effect=with_hold):
            self.run_job()
        path = self.path + "/events"
        self.assertEqual(self.call(path, filter="lane_review", route_id="R002")["total"], 0)
        (event,) = self.call(path, filter="lane_review")["items"]
        self.assertEqual(event["reason"], "ambiguous_lane_assignment")
        self.assertEqual(self.call(path, filter="movement", route_id=event["route_id"])["total"], 0)

    def test_recount_and_export_both_parts(self):
        data = self.prepare()
        data["request_id"] = str(uuid4())
        job = self.run_job(data)
        self.assertEqual(job["summary"]["total"], 1)
        self.assertEqual(job["summary"]["unknown"], 1)
        self.assertEqual(job["itc"]["status"], "held")
        self.assertEqual(job["itc"]["eligible_starts"], [])
        self.assertEqual(self.call(self.path + "/events", filter="unknown")["total"], 1)
        self.assertEqual(job["quality"]["observations"], 8)
        self.assertEqual(self.call("jobs", data)["job_id"], job["job_id"])
        self.call("jobs", dict(data, sensitivity=False), 409)
        self.call(self.path, shift_id=str(uuid4()), code=409)
        self.assertEqual(len(self.call("source")["jobs"]), 1)
        (event,) = self.call(self.path + "/events", filter="movement", route_id="R001")["items"]
        self.assertEqual(
            [event[k + "_clip"]["seq"] for k in ["entry_before", "entry", "exit_before", "exit"]],
            [0, 0, 1, 1],
        )
        self.assertEqual((event["entry_us"], event["exit_us"]), (750000, 2750000))
        self.assertEqual(self.call(self.path + "/events", filter="exception")["total"], 0)
        action = dict(
            event_id=event["id"],
            revision=0,
            decision="accept",
            note="checked frames",
            vehicle_class="CAR",
            reviewer="forged",
        )
        self.call(self.path + "/decisions", action)
        self.call(self.path + "/decisions", action, 409)
        self.assertEqual(self.call(self.path)["summary"]["unknown"], 0)
        self.assertEqual(self.call(self.path + "/events", filter="unknown")["total"], 0)
        reference = [
            dict(
                route_id="R001",
                entry_us=750000,
                exit_us=2750000,
                session_id=self.field.sid,
                vehicle_class="CAR",
            )
        ]
        test = dict(reference=reference, tolerance_ms=200, revision=1, fully_reviewed=True)
        self.call(self.path + "/validate", dict(test, fully_reviewed=False), 409)
        self.assertEqual(self.call(self.path + "/validate", test)["validation"]["matched"], 1)
        self.call(self.path + "/freeze", dict(revision=2))
        self.call(self.path + "/decisions", dict(action, revision=3), 409)
        exported = self.call(self.path + "/ledger")
        self.assertEqual(exported["status"], "frozen")
        self.assertEqual(exported["history"][0]["reviewer"], self.access.reviewer)
        self.assertNotIn("forged", json.dumps(exported))
        self.assertEqual(exported["original"][0]["vehicle_class"], "UNKNOWN")
        with zipfile.ZipFile(BytesIO(self.call(self.path + "/export"))) as wb:
            self.assertIsNone(wb.testzip())
            self.assertIn("xl/workbook.xml", wb.namelist())
        self.assertFalse((self.home / "reviews.sqlite3").exists())
        with tmc_jobs.database(self.home, True) as db:
            db.execute("UPDATE history SET reviewer='tampered' WHERE revision=1")
        self.call(self.path + "/ledger", code=409)
        self.call(self.path + "/export", code=409)

    def test_class_proposal_tracks_the_latest_snapshot_without_overwriting_field_review(self):
        from study_classification.itc import detail

        self.pts.return_value = list(range(0, 2_000_000, 250_000))
        with self.field.store.db() as db:
            for seq, raw in db.execute("SELECT seq,result FROM segments ORDER BY seq").fetchall():
                geometry = FrameGeometry(8 * seq + 1)
                for i in range(8 * seq, 8 * seq + 8):
                    y = 0.2 + 0.04 * i
                    geometry.append(i * 250_000, [(1, [0.48, y - 0.05, 0.52, y])])
                result = json.loads(raw)
                result.update(
                    frames=8,
                    session_frames=8 * (seq + 1),
                    review_candidates=[],
                    counts={"LV": 1},
                    uvh_samples=7,
                    session_uvh_samples=7 * (seq + 1),
                    **geometry.export(),
                )
                support = 12 if seq else 6
                result["tracks_detail"][0].update(
                    label="car",
                    study_class="LV",
                    reason="consistent_track_votes",
                    supporting_views=support,
                    last_frame=result["session_frames"],
                    **detail("LV", support, {"Sedan": support, "Two-wheeler": 1}),
                )
                db.execute("UPDATE segments SET result=? WHERE seq=?", (json.dumps(result), seq))
        job = self.run_job()
        self.assertEqual(job["quality"]["class_proposals"], 1)
        self.assertEqual(job["summary"]["pending"], 1)
        (trip,) = self.call(self.path + "/events", filter="movement")["items"]
        self.assertEqual((trip["field_vehicle_class"], trip["vehicle_class"]), ("UNKNOWN", "CAR"))
        self.assertEqual((trip["class_support"], trip["class_views"]), (12, 13))
        self.assertTrue(trip["class_conflict"])
        self.assertEqual(self.field.get("review").json()["itc_crossing_classes"], {"UNKNOWN": 1})
        response = self.field.client.post(
            field.BASE + "/review", json=dict(self.field.intent, label="UNKNOWN")
        )
        self.assertEqual(response.status_code, 200)
        updated = self.run_job()
        self.assertEqual(updated["summary"]["unknown"], 1)
        self.assertFalse(updated["quality"].get("class_proposals"))

    def test_private_campaign_archive_exports_only_explicit_sealed_drafts(self):
        from datetime import date
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from hashlib import sha256
        import runpy
        from traffic_api.hsr_project import template
        from traffic_api.field_export import NotReady

        package = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/tmc-campaign.py"))[
            "package"
        ]
        project, _ = template(date(2027, 1, 11))
        (self.home / "hsr.json").write_text(project.model_dump_json(), encoding="utf-8")
        job = self.run_job()
        selected = [job["job_id"]]
        with TemporaryDirectory() as folder:
            path = Path(folder) / "delivery.zip"
            with self.assertRaises(NotReady):
                package(self.home, path, selected, True)
            self.call(self.path + "/freeze", dict(revision=0))
            result = package(self.home, path, selected, True)
            self.assertEqual((result["status"], result["covered_quarters"]), ("held", 0))
            with zipfile.ZipFile(path) as z:
                manifest = json.loads(z.read("manifest.json"))
                self.assertTrue(manifest["footage_included"])
                self.assertFalse(manifest["certified"])
                self.assertEqual(len(z.read("quarter-coverage.csv").splitlines()), 577)
                self.assertEqual(len(z.read("classified-movements.csv").splitlines()), 1)
                self.assertIn(f"recounts/{selected[0]}/draft.xlsx", manifest["files"])
                for name, checksum in manifest["files"].items():
                    self.assertEqual(sha256(z.read(name)).hexdigest(), checksum)
            with self.assertRaises(NotReady):
                package(self.home, path, selected, True)

    def test_missed_journey_requires_evidence_and_cannot_be_double_counted_on_undo(self):
        self.run_job()
        (original,) = self.call(self.path + "/events")["items"]
        payload = dict(
            revision=0,
            session_id=self.field.sid,
            vehicle_class="VAN",
            route_id="R001",
            entry_us=750000,
            exit_us=2750000,
            note="Gross weight checked in file 17",
        )
        self.call(self.path + "/manual", payload, 409)
        self.call(self.path + "/manual", dict(payload, session_id="other"), 409)
        self.call(self.path + "/manual", dict(payload, entry_us=150000, note="bad@reference"), 409)
        self.assertEqual(self.call(self.path + "/events")["total"], 1)
        reject = dict(event_id=original["id"], decision="reject", revision=0, note="incorrect identity")
        self.call(self.path + "/decisions", reject)
        self.call(self.path + "/manual", dict(payload, revision=1))
        self.call(self.path + "/decisions", dict(reject, revision=2, decision="pending"), 409)
        (manual,) = self.call(self.path + "/events", filter="accept")["items"]
        self.assertEqual(manual["reason"], "manual_addition")
        self.assertEqual((manual["entry_clip"]["seq"], manual["exit_clip"]["seq"]), (0, 1))
        self.call(self.path + "/decisions", dict(reject, event_id=manual["id"], revision=2))
        self.call(self.path + "/decisions", dict(reject, revision=3, decision="pending"))
        self.assertEqual(self.call(self.path)["summary"]["total"], 1)

    def test_gap_in_media_and_claimed_coverage(self):
        with self.field.store.db() as db:
            db.execute("UPDATE segments SET seconds=40 WHERE seq=1")
            db.execute("UPDATE segments SET discontinuity=1 WHERE seq=0")
        self.assertFalse(self.run_job()["context"]["continuous"])
        with self.field.store.db() as db:
            db.execute("UPDATE segments SET source_pts_discontinuity=1 WHERE seq=1")
        self.call("source", code=409)

    def test_coverage_and_freshness(self):
        self.run_job()
        self.geometry(sparse=True)
        self.call("source", code=409)
        self.call(self.path + "/freeze", dict(revision=0), 409)
        self.call(self.path + "/export", code=409)
        self.geometry()
        self.field.last.write_bytes(b"changed")
        self.call(self.path + "/ledger", code=409)

    def test_no_publication_on_mismatched_timing(self):
        self.pts.return_value = [0, 500000, 1000002, 1500000]
        job = self.run_job(expected="failed")
        self.assertIn("times", job["error"])
        self.assertIsNone(job["summary"])
        self.assertEqual(self.call(self.path + "/events")["total"], 0)
        self.pts.return_value = [0, 500000, 1000001, 1500000]
        self.assertEqual(self.run_job()["job_id"], job["job_id"])

    def test_complete_large_observer_reference_survives_desktop_transport(self):
        job = self.run_job()
        session = job["context"]["sessions"][0]
        # Synthetic times only. Exercise the full reference size without
        # generating overlapping timing candidates for the matcher.
        reference = [
            dict(
                session_id=session,
                route_id="R001",
                vehicle_class="UNKNOWN",
                entry_us=i * 10,
                exit_us=i * 10 + 1,
            )
            for i in range(100_000)
        ]
        result = self.call(
            self.path + "/validate",
            dict(reference=reference, tolerance_ms=0, revision=0, fully_reviewed=True),
        )
        self.assertEqual(result["validation"]["reference"], 100_000)
        self.assertEqual(result["validation"]["missed"], 100_000)

    def test_denied_and_unknown_actions(self):
        payload = self.prepare()
        self.call("source", {}, 404)
        self.call("jobs", dict(payload, source_id="not-a-digest"), 422)
        self.call("jobs", dict(payload, plan=dict(plan(), routes=[])), 409)
        self.call("jobs", dict(payload, plan={"x": "a" * 140000}), 409)
        self.call("jobs", dict(payload, plan={"x": "a" * 4194304}), 422)
        self.client.post(roles.ROLE_API, json=dict(sid=roles.MEMBER, name="Read", role="viewer", revision=0))
        viewer = self.desk(roles.registry(self.home, roles.MEMBER))
        self.call("source", client=viewer)
        self.call("jobs", payload, 403, viewer)
        self.call("suggest", dict(source_id=payload["source_id"]), 403, viewer)
        self.run_job()
        self.call(self.path + "/export", code=403, client=viewer)
        self.call(self.path + "/freeze", dict(revision=0), 403, viewer)
        self.call(self.path + "/reopen", dict(revision=0), 403, viewer)
        self.call(self.path + "/retry", dict(revision=0), 403, viewer)

    def test_manual_two_anchors_required_and_reversible(self):
        self.geometry([0.2, 0.25, 0.35, 0.4, 0.6, 0.65, 0.66, 0.68])
        self.run_job()
        (item,) = self.call(self.path + "/events")["items"]
        request = dict(
            revision=0, event_id=item["id"], decision="accept", note="confirmed by video", route_id="R001"
        )
        self.call(self.path + "/decisions", request, 409)
        self.call(self.path + "/decisions", dict(request, entry_us=750000, exit_us=3450000))
        job = self.call(self.path)
        self.assertEqual(job["summary"]["total"], 1)
        (row,) = self.call(self.path + "/events")["items"]
        self.assertEqual(row["exit_clip"]["seq"], 1)
        self.call(self.path + "/decisions", dict(request, revision=1, decision="pending"))
        self.assertEqual(self.call(self.path)["summary"]["total"], 0)

    def test_edit_invalidates_independent_score(self):
        self.run_job()
        self.call(
            self.path + "/validate", dict(reference=[], tolerance_ms=10, revision=0, fully_reviewed=True)
        )
        (item,) = self.call(self.path + "/events")["items"]
        self.call(
            self.path + "/decisions", dict(event_id=item["id"], decision="reject", note="reject", revision=1)
        )
        self.assertIsNone(self.call(self.path)["validation"])
        self.assertEqual(self.call(self.path)["summary"]["total"], 0)
        self.assertEqual(self.call(self.path + "/events", filter="reject")["total"], 1)

    def test_reopen_frozen_with_manual_and_validation_across_generations(self):
        parent = self.run_job()["job_id"]
        (event,) = self.call(self.path + "/events")["items"]
        self.call(self.path + "/reopen", dict(revision=0), 409)
        self.call(
            self.path + "/decisions",
            dict(revision=0, event_id=event["id"], decision="accept", vehicle_class="CAR", note="checked"),
        )
        self.call(
            self.path + "/manual",
            dict(
                revision=1,
                session_id=self.field.sid,
                route_id="R001",
                vehicle_class="CAR",
                entry_us=150000,
                exit_us=600000,
                note="B" * 1000,
            ),
        )
        self.call(
            self.path + "/validate", dict(revision=2, fully_reviewed=True, reference=[], tolerance_ms=10)
        )
        self.call(self.path + "/freeze", dict(revision=3))
        original = self.call(self.path + "/ledger")
        self.assertIsNotNone(original["validation"])
        self.call(self.path + "/reopen", dict(revision=3), 409)
        request = dict(revision=4, request_id=str(uuid4()), reviewer="forged")
        child = self.call(self.path + "/reopen", request)
        self.assertEqual(child, self.call(self.path + "/reopen", request))
        self.assertEqual((child["revision"], child["status"]), (5, "review"))
        self.assertNotEqual(child["job_id"], parent)
        path = "jobs/" + child["job_id"]
        copied = self.call(path + "/ledger")
        self.assertEqual(copied["summary"]["total"], 2)
        self.assertIsNone(copied["validation"])
        self.assertIsNone(copied["frozen_digest"])
        self.assertNotIn("itc_binding", copied["context"])
        self.assertFalse(copied["context"]["frozen"])
        self.assertIsNone(copied["context"]["validation"])
        self.assertEqual(copied["context"]["job_id"], child["job_id"])
        self.assertEqual(
            copied["context"]["reopened_from"],
            dict(job_id=parent, revision=4, frozen_digest=original["frozen_digest"]),
        )
        self.assertEqual(copied["events"], original["events"])
        self.assertEqual(copied["original"], original["original"])
        self.assertEqual(copied["history"][:-1], original["history"])
        self.assertEqual(copied["history"][-1]["reviewer"], self.access.reviewer)
        self.call(
            path + "/decisions",
            dict(revision=5, event_id=event["id"], decision="reject", note="mistaken identity"),
        )
        self.assertEqual(self.call(path)["summary"]["total"], 1)
        self.call(path + "/freeze", dict(revision=6))
        sealed = self.call(path + "/ledger")
        second = self.call(path + "/reopen", dict(revision=7))
        ledger = self.call("jobs/" + second["job_id"] + "/ledger")
        self.assertEqual(ledger["history"][:-1], sealed["history"])
        self.assertEqual(ledger["history"][:4], original["history"])
        self.assertEqual(ledger["events"], sealed["events"])
        self.assertEqual(self.call(self.path + "/ledger"), original)
        self.assertEqual(len(self.call("source")["jobs"]), 3)
        with tmc_jobs.database(self.home, True) as db:
            db.execute("UPDATE history SET reviewer='invalid' WHERE job=?", (parent,))
        self.call(self.path + "/reopen", request, 409)
        self.field.last.write_bytes(b"replaced")
        self.call(path + "/reopen", dict(revision=7), 409)

    def test_busy_recounts_wait_in_order_with_deduplication(self):
        submitted = [dict(self.prepare(), request_id=str(uuid4())) for _ in range(4)]
        original = tmc_jobs.recount
        release, started = Event(), Event()
        seen = []

        def hold(src, plan, job, sensitivity, progress):
            seen.append(job)
            started.set()
            if not release.wait(15):
                raise AssertionError("queue did not release")
            return original(src, plan, job, sensitivity, progress)

        jobs = []
        with patch.object(tmc_jobs, "_WORKERS", 1), patch.object(tmc_jobs, "recount", side_effect=hold):
            try:
                for data in submitted:
                    jobs.append(self.call("jobs", data)["job_id"])
                self.assertTrue(started.wait(5))
                with tmc_jobs.database(self.home, True) as db:
                    db.execute("UPDATE jobs SET updated=0")
                listing = self.call("source")["jobs"]
                self.assertEqual([row["status"] for row in listing], ["running"] * 4)
                self.assertEqual([row["queued"] for row in listing], [True, True, True, False])
                self.assertEqual(self.call("jobs", submitted[2])["job_id"], jobs[2])
                self.assertTrue(self.call("jobs/" + jobs[1])["queued"])
                self.assertEqual(seen, jobs[:1])
            finally:
                release.set()
                for job in jobs:
                    self.wait_job("jobs/" + job)
        self.assertEqual(seen, jobs)

    def test_retry_failed_or_interrupted_and_list_full_history(self):
        payload = dict(self.prepare(), request_id=str(uuid4()))
        self.pts.return_value = [0, 500000, 1000002, 1500000]
        job = self.run_job(payload, expected="failed")["job_id"]
        self.pts.return_value = [0, 500000, 1000000, 1500000]
        self.call(self.path + "/retry", dict(revision=1), 409)
        self.assertEqual(self.call(self.path + "/retry", dict(revision=0))["job_id"], job)
        self.assertEqual(self.wait_job(self.path)["summary"]["total"], 1)
        self.call(self.path + "/retry", dict(revision=0), 409)
        with tmc_jobs.database(self.home, True) as db:
            db.executemany(
                "INSERT INTO jobs(id,camera,shift,source,created,spec,status,progress,attempt,updated) "
                "SELECT ?,camera,shift,source,created,spec,'running',0,?,0 FROM jobs WHERE id=?",
                [(f"{i:064x}", uuid4().hex, job) for i in range(101)],
            )
        self.assertEqual(len(self.call("source")["jobs"]), 102)
        path = "jobs/" + "0" * 64
        self.assertEqual(self.call(path)["status"], "failed")
        self.call(path + "/retry", dict(revision=0))
        self.assertEqual(self.wait_job(path)["summary"]["total"], 1)

    def test_draft_access_does_not_grant_signoff_or_export(self):
        for revision, role in enumerate(("operator", "reviewer")):
            with self.subTest(role=role):
                response = self.client.post(
                    roles.ROLE_API, json=dict(sid=roles.MEMBER, name="Editor", role=role, revision=revision)
                )
                self.assertEqual(response.status_code, 200)
                editor = self.desk(roles.registry(self.home, roles.MEMBER))
                payload = dict(self.prepare(), request_id=str(uuid4()))
                job = self.call("jobs", payload, client=editor)
                path = "jobs/" + job["job_id"]
                self.wait_job(path)
                (event,) = self.call(path + "/events", client=editor)["items"]
                self.call(
                    path + "/decisions",
                    dict(revision=0, event_id=event["id"], decision="reject", note="not present"),
                    client=editor,
                )
                self.call(
                    path + "/manual",
                    dict(
                        revision=1,
                        entry_us=150000,
                        exit_us=600000,
                        session_id=self.field.sid,
                        vehicle_class="CAR",
                        route_id="R001",
                        note="new journey",
                    ),
                    client=editor,
                )
                self.call(path + "/freeze", dict(revision=2), 403, editor)
                self.call(path + "/export", code=403, client=editor)
                if role == "operator":
                    self.call(path + "/validate", dict(revision=2), 403, editor)
                self.call(path + "/freeze", dict(revision=2))
                child = self.call(path + "/reopen", dict(revision=3), client=editor)
                self.assertEqual(child["status"], "review")

    def test_linked_recovery_cannot_count_the_companion_twice(self):
        original = tmc_jobs.recount

        def with_recovery(*args, **kwargs):
            events, quality, context = original(*args, **kwargs)
            first = dict(events[0], kind="exception", reason="missing_exit")
            second = dict(first, track_id=2, ordinal=1, id="a" * 64, reason="missing_entry")
            overlapping = dict(second, ordinal=2, id="b" * 64)
            first["recovery"] = dict(method="paired", exit_track_id=2, exit_ordinal=1)
            second["recovery_partner"] = dict(
                entry_track_id=first["track_id"], entry_ordinal=first["ordinal"]
            )
            return [first, second, overlapping], quality, context

        with patch.object(tmc_jobs, "recount", side_effect=with_recovery):
            self.run_job()
        path = self.path + "/events"
        (entry,) = self.call(path, filter="recovery")["items"]
        self.assertEqual(self.call(path, filter="recovery", route_id="R002")["total"], 0)
        accept = dict(
            event_id=entry["id"],
            decision="accept",
            revision=0,
            route_id="R001",
            vehicle_class="CAR",
            entry_us=750000,
            exit_us=2750000,
            note="checked both clips",
        )
        partner = dict(accept, event_id="a" * 64, revision=1, entry_us=150000, exit_us=600000)
        overlapping = dict(accept, event_id="b" * 64, revision=1, entry_us=650000)
        save = self.path + "/decisions"
        self.call(save, accept)
        self.assertEqual(self.call(path, filter="pending")["total"], 2)
        self.assertEqual(self.call(path, filter="recovery")["items"][0]["decision"], "accept")
        self.call(save, partner, 409)
        self.call(save, overlapping, 409)
        self.call(save, dict(accept, decision="pending", revision=1))
        self.call(save, dict(partner, revision=2))
        self.call(save, dict(accept, revision=3), 409)
        self.assertEqual(self.call(self.path)["summary"]["total"], 1)

    def test_orphaned_queue_entry_resumes_once_and_legacy_retry_uses_new_policy(self):
        data = dict(self.prepare(), request_id=str(uuid4()))
        with patch.object(tmc_jobs, "_schedule"):
            parked = self.call("jobs", data)
        self.assertTrue(self.call("jobs/" + parked["job_id"])["queued"])
        resumed = self.run_job(data)
        self.assertEqual(resumed["job_id"], parked["job_id"])
        self.assertEqual(len(self.call("source")["jobs"]), 1)
        with patch.object(tmc_jobs, "POLICY", "directed-gates-2"):
            self.pts.return_value = [0, 500000, 1000002, 1500000]
            failed = self.run_job(expected="failed")
        self.pts.return_value = [0, 500000, 1000000, 1500000]
        retry_path = self.path + "/retry"
        first = self.call(retry_path, dict(revision=0))
        first_path = "jobs/" + first["job_id"]
        self.assertEqual(self.wait_job(first_path)["context"]["policy"], tmc_jobs.POLICY)
        self.call(first_path + "/freeze", dict(revision=0))
        second = self.call(retry_path, dict(revision=0))
        self.wait_job("jobs/" + second["job_id"])
        self.assertEqual(len({first["job_id"], second["job_id"], resumed["job_id"], failed["job_id"]}), 4)
        self.assertEqual(self.call(self.path)["status"], "failed")
        self.assertEqual(self.call(first_path)["status"], "frozen")

    def test_earlier_policy_frozen_evidence_remains_readable_and_editable_in_a_copy(self):
        with patch.object(tmc_jobs, "POLICY", "directed-gates-2"):
            self.run_job()
            self.call(self.path + "/freeze", dict(revision=0))
            old = self.call(self.path + "/ledger")
        child = self.call(self.path + "/reopen", dict(revision=1))
        self.assertEqual(self.call(self.path + "/ledger"), old)
        version = self.call("jobs/" + child["job_id"] + "/ledger")
        self.assertEqual(version["context"]["policy"], "directed-gates-2")
        self.assertEqual(version["events"], old["events"])
        fresh = self.run_job()
        self.assertEqual(fresh["context"]["policy"], tmc_jobs.POLICY)
        self.assertNotEqual(fresh["job_id"], old["job_id"])
