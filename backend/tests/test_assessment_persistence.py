from __future__ import annotations

import copy
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import select, func, text, update
from sqlalchemy.exc import DBAPIError

from study_classification.contracts import JobToken, make_assessment, HASH_FIELDS
from traffic_api import assessments
from traffic_api.models import (Site, Camera, ModelVersion, VehicleClass, VehicleTrack, AnalysisSession,
    StudyAssessment, AssessmentContext, AssessmentDelivery, CurrentStudyAssessment, AssessmentQuarantine)
from traffic_api.persistence import TrackWriter, LABEL_CODES
from postgres_test_helper import isolated_postgres_schema


def fixture(camera=None, sid=None, bundle=None, revision=1, track=7, label="car", status="classified"):
    camera, sid, bundle = camera or uuid4(), sid or uuid4(), bundle or uuid4()
    provenance = {key: "a" * 64 for key in HASH_FIELDS}
    provenance.update(engine="openvino", device="CPU", precision="float32")
    stamp = "2026-11-08T10:00:00Z"
    token = JobToken(camera_id=str(camera), session_id=str(sid), source_track_id=track,
        source_frame_id=10, source_occurred_at=stamp, bundle_id=str(bundle),
        classifier_model_version="test-model-v1", taxonomy_version="study-v1",
        preprocessing_sha256="a" * 64, observed_label=label)
    event = make_assessment(token, revision=revision, status=status, reason="test-prediction",
        probabilities=[.8,.1,.05,.05] if status == "classified" else None,
        completed_at="2026-11-08T10:00:01Z", provenance=provenance)
    context = dict(camera_id=camera, session_id=sid, bundle_id=bundle,
        classifier_model_version="test-model-v1", taxonomy_version="study-v1", provenance=provenance)
    return event, context


class AssessmentIngressTests(unittest.TestCase):
    def test_volatile_ack_and_historical_context_no_io(self):
        event, context = fixture()
        writer = TrackWriter("unused", "unused.sqlite")
        writer.prepare_capture(context["camera_id"], uuid4())
        with patch("sqlite3.connect", side_effect=AssertionError("ingress performed IO")):
            self.assertTrue(writer.register_assessment_context(**context))
            writer.prepare_capture(uuid4(), uuid4())
            self.assertTrue(writer.submit_assessment(event))
        health = writer.snapshot()["assessments"]
        self.assertEqual(health["queue_accepted_volatile"], 1)
        self.assertEqual(health["sqlite_journaled"], 0)
        self.assertGreater(health["queue_pending_bytes"], 0)

    def test_bad_contract_and_changed_context_rejected_without_queue_ack(self):
        event, context = fixture()
        writer = TrackWriter("unused", "unused.sqlite")
        writer.prepare_capture(context["camera_id"], uuid4())
        self.assertTrue(writer.register_assessment_context(**context))
        self.assertFalse(writer.register_assessment_context(**{**context, "bundle_id": uuid4()}))
        self.assertFalse(writer.submit_assessment({**event, "image": "base64"}))
        self.assertFalse(writer.submit_assessment({**event, "assessment_revision": 2}))
        self.assertEqual(writer.snapshot()["assessments"]["dropped_count"], 3)

    def test_outage_restart_retains_assessment_metadata_and_byte_limits(self):
        def unavailable():
            raise OSError("test database unavailable")
        event, context = fixture()
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/"outbox.sqlite"
            writer = TrackWriter("unused", path, session_factory=unavailable)
            writer.prepare_capture(context["camera_id"], uuid4())
            writer.open()
            try:
                self.assertTrue(writer.register_assessment_context(**context))
                self.assertTrue(writer.submit_assessment(event))
                deadline = time.monotonic()+3
                while time.monotonic()<deadline and writer.snapshot()["assessments"]["sqlite_journaled"] != 1:
                    time.sleep(.01)
                state=writer.snapshot()["assessments"]
                self.assertEqual(state["sqlite_journaled"], 1)
                self.assertEqual(state["queue_accepted_volatile"], 0)
                self.assertGreater(state["sqlite_pending_bytes"], 0)
            finally:
                writer.close(2)
            writer2=TrackWriter("unused",path,session_factory=unavailable)
            writer2.open()
            try:
                self.assertEqual(writer2.snapshot()["assessments"]["sqlite_journaled"],1)
                with closing(sqlite3.connect(path)) as db:
                    payloads=[json.loads(row[0]) for row in db.execute("SELECT payload FROM track_outbox")]
                self.assertEqual(payloads[1]["assessment"],event)
            finally:
                writer2.close(2)

    def test_failed_local_context_journal_can_register_again_and_accepted_assessment_is_retained(self):
        event,context=fixture()
        writer=TrackWriter("unused","unused.sqlite")
        writer.prepare_capture(context["camera_id"],uuid4())
        self.assertTrue(writer.register_assessment_context(**context))
        first=writer._queue.get_nowait()
        writer._record_local_failure(OSError(),consumed_ingress=True,event=first)
        self.assertTrue(writer.register_assessment_context(**context))
        self.assertEqual(writer._queue.get_nowait()["kind"],"assessment_context")
        self.assertTrue(writer.submit_assessment(event))
        queued=writer._queue.get_nowait()
        writer._record_local_failure(OSError(),consumed_ingress=True,event=queued)
        state=writer.snapshot()["assessments"]
        # A local write failure retains writer ownership for retry. The live
        # worker holds the dequeued head; it must not turn into a silent drop.
        self.assertEqual(state["queue_accepted_volatile"],1)
        self.assertGreater(state["queue_pending_bytes"],0)
        self.assertEqual(state["dropped_count"],0)

    def test_affected_sqlite_uses_full_sync_rollback_fallback(self):
        from traffic_api.persistence import _sqlite_journal_mode
        with patch("sqlite3.sqlite_version_info",(3,50,4)):
            self.assertEqual(_sqlite_journal_mode(),"DELETE")
        with patch("sqlite3.sqlite_version_info",(3,50,7)):
            self.assertEqual(_sqlite_journal_mode(),"WAL")
        with patch("sqlite3.sqlite_version_info",(3,51,3)):
            self.assertEqual(_sqlite_journal_mode(),"WAL")


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "explicit isolated PostgreSQL required")
class AssessmentPostgresTests(unittest.TestCase):
    def setUp(self):
        self.scope=isolated_postgres_schema()
        self.schema,self.engine,self.factory=self.scope.__enter__()
        with self.factory() as db:
            site=Site(name="assessment-test")
            model=ModelVersion(version="test-detector",weights_ref="test",license_id="test",settings={})
            db.add_all([site,model]);db.flush()
            camera=Camera(site_id=site.id,name="test",media_path="test")
            db.add(camera)
            db.add_all([VehicleClass(code=code,label=code) for code in LABEL_CODES.values()])
            db.commit()
            self.camera,self.model=camera.id,model.id
        self.sid,self.bundle=uuid4(),uuid4()
        self.event,self.context=fixture(self.camera,self.sid,self.bundle)
        self.temp=tempfile.TemporaryDirectory()
        self.writer=TrackWriter("unused",Path(self.temp.name)/"outbox.sqlite",session_factory=self.factory)
        self.writer.prepare_capture(self.camera,self.model)

    def tearDown(self):
        self.writer.close(2)
        self.temp.cleanup()
        self.scope.__exit__(None,None,None)

    def register(self, db):
        assessments.apply_context(db,{**self.context,"detector_model_version_id":self.model})

    def frame(self, db, *, sid=None, frame=10):
        self.writer._apply(db,dict(kind="frame",camera_id=str(self.camera),model_version_id=str(self.model),
            session_id=str(sid or self.sid),frame_id=frame,timestamp="2026-11-08T10:00:00Z",
            objects=[dict(track_id=7,label="car",confidence=.9,box=[0,0,1,1])]))

    def test_before_track_persists_independently_then_attaches_closed_track(self):
        with self.factory() as db:
            self.register(db);assessments.apply_assessment(db,self.event);db.commit()
            self.assertEqual(db.scalar(select(func.count()).select_from(AnalysisSession)),0)
            self.assertEqual(db.get(AssessmentDelivery, self.event["event_id"]).state,"pending")
            self.frame(db)
            self.writer._apply(db,dict(kind="end",session_id=str(self.sid),reason="stopped"))
            db.execute(update(AssessmentDelivery).values(checked_at=datetime.now(timezone.utc)-timedelta(seconds=2)))
            assessments.resolve_pending(db);db.commit()
            track=db.scalar(select(VehicleTrack))
            self.assertIsNotNone(track.ended_at)
            self.assertEqual(track.end_reason,"stopped")
            self.assertEqual(track.observation_count,1)
            self.assertEqual(db.get(AssessmentDelivery,self.event["event_id"]).track_id,track.id)
            self.assertEqual(assessments.latest_for_tracks(db,[track.id])[track.id]["study_class"],"LV")

    def test_gappy_out_of_order_history_and_payload_duplicate_conflict(self):
        high,_=fixture(self.camera,self.sid,self.bundle,revision=90)
        low,_=fixture(self.camera,self.sid,self.bundle,revision=2)
        with self.factory() as db:
            self.register(db);self.frame(db)
            assessments.apply_assessment(db,high);assessments.apply_assessment(db,low)
            assessments.apply_assessment(db,high);db.commit()
            self.assertEqual(db.scalar(select(func.count()).select_from(StudyAssessment)),2)
            self.assertEqual(db.scalar(select(CurrentStudyAssessment.assessment_revision)),90)
            changed={**high,"reason":"different-reason"}
            with self.assertRaisesRegex(ValueError,"payload_conflict"):
                assessments.apply_assessment(db,changed)

    def test_missing_track_does_not_bind_reused_numeric_id_in_new_session(self):
        with self.factory() as db:
            self.register(db);assessments.apply_assessment(db,self.event)
            self.frame(db,sid=uuid4())
            assessments.resolve_pending(db);db.commit()
            self.assertEqual(db.get(AssessmentDelivery,self.event["event_id"]).state,"pending")
            self.assertIsNone(db.scalar(select(CurrentStudyAssessment.event_id)))

    def test_expiry_connected_attempt_budget_and_immutable_history(self):
        with self.factory() as db:
            self.register(db);assessments.apply_assessment(db,self.event);db.commit()
            db.execute(update(AssessmentDelivery).values(attempts=assessments.MAX_PENDING_ATTEMPTS-1,
                checked_at=datetime.now(timezone.utc)-timedelta(days=10)))
            assessments.resolve_pending(db);db.commit()
            delivery=db.get(AssessmentDelivery,self.event["event_id"])
            self.assertEqual(delivery.state,"expired")
            self.assertEqual(delivery.reason,"missing_track_retry_budget_exhausted")
            self.assertLessEqual(delivery.active_age_seconds,1)
            with self.assertRaises(DBAPIError):
                with db.begin_nested():
                    db.execute(update(StudyAssessment).values(assessment_status="error"))
            with self.assertRaises(DBAPIError):
                with db.begin_nested():
                    db.execute(update(AssessmentContext).values(classifier_model_version="changed"))

    def test_replay_poison_conflict_continues_frames_commit_before_delete(self):
        self.writer.open()
        self.writer.close(2)
        with closing(sqlite3.connect(self.writer.outbox_path)) as outbox:
            self.writer._store_outbox(outbox,{"kind":"assessment_context","context":assessments.normalize_context(
                **self.context,detector_model_version_id=self.model)})
            self.writer._store_outbox(outbox,{"kind":"assessment","assessment":self.event})
            self.writer._store_outbox(outbox,{"kind":"assessment","assessment":{**self.event,"reason":"changed"}})
            self.writer._store_outbox(outbox,{"kind":"assessment","assessment":None})
            self.writer._store_outbox(outbox,dict(kind="frame",camera_id=str(self.camera),model_version_id=str(self.model),
                session_id=str(self.sid),frame_id=10,timestamp="2026-11-08T10:00:00Z",
                objects=[dict(track_id=7,label="car",confidence=.9,box=[0,0,1,1])]))
            self.writer._replay(outbox)
            self.assertEqual(outbox.execute("SELECT COUNT(*) FROM track_outbox").fetchone()[0],0)
        with self.factory() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(StudyAssessment)),1)
            self.assertEqual(db.scalar(select(func.count()).select_from(AssessmentQuarantine)),2)
            self.assertEqual(db.scalar(select(func.count()).select_from(VehicleTrack)),1)

    def test_crash_after_postgres_commit_before_sqlite_delete_replay_safe(self):
        with self.factory() as db:
            self.register(db);self.frame(db);assessments.apply_assessment(db,self.event);db.commit()
        # This is exactly the surviving local row after PG committed and local deletion failed.
        self.writer.open();self.writer.close(2)
        with closing(sqlite3.connect(self.writer.outbox_path)) as outbox:
            self.writer._store_outbox(outbox,{"kind":"assessment","assessment":self.event})
            self.writer._replay(outbox)
        with self.factory() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(StudyAssessment)),1)
            self.assertEqual(db.scalar(select(func.count()).select_from(CurrentStudyAssessment)),1)

    def test_concurrent_duplicate_and_gappy_revision_writers(self):
        with self.factory() as db:
            self.register(db);self.frame(db);db.commit()
        high,_=fixture(self.camera,self.sid,self.bundle,revision=500)
        low,_=fixture(self.camera,self.sid,self.bundle,revision=7)
        def send(event):
            with self.factory() as db:
                assessments.apply_assessment(db,event);db.commit()
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(send,[high,low,high,low]))
        with self.factory() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(StudyAssessment)),2)
            self.assertEqual(db.scalar(select(CurrentStudyAssessment.assessment_revision)),500)

    def test_pending_total_row_and_byte_admission_bounds_preserve_events(self):
        second,_=fixture(self.camera,self.sid,self.bundle,revision=20,track=20)
        third,_=fixture(self.camera,self.sid,self.bundle,revision=30,track=30)
        with self.factory() as db:
            self.register(db)
            with patch.object(assessments,"MAX_PENDING_ROWS",1):
                assessments.apply_assessment(db,self.event)
                assessments.apply_assessment(db,second)
            with patch.object(assessments,"MAX_PENDING_BYTES",1):
                assessments.apply_assessment(db,third)
            db.commit()
            self.assertEqual(db.scalar(select(func.count()).select_from(StudyAssessment)),3)
            states=db.scalars(select(AssessmentDelivery).order_by(AssessmentDelivery.state)).all()
            self.assertEqual(sum(row.state=="pending" for row in states),1)
            expired=[row for row in states if row.state=="expired"]
            self.assertEqual(len(expired),2)
            self.assertTrue(all(row.reason=="missing_track_inbox_capacity_exceeded" for row in expired))

    def test_wrong_bundle_provenance_or_taxonomy_cannot_mutate_registered_session(self):
        with self.factory() as db:
            self.register(db);db.commit()
            for context in ({**self.context,"bundle_id":uuid4()},
                            {**self.context,"taxonomy_version":"another-version"}):
                with self.assertRaisesRegex(ValueError,"context_identity_conflict"):
                    assessments.apply_context(db,{**context,"detector_model_version_id":self.model})
            forged=copy.deepcopy(self.event)
            forged["provenance"]["classifier_sha256"]="b"*64
            with self.assertRaises(ValueError):assessments.apply_assessment(db,forged)
            self.assertEqual(db.scalar(select(func.count()).select_from(StudyAssessment)),0)


if __name__ == "__main__":
    unittest.main()
