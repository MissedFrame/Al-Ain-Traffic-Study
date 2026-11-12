"""Real PostgreSQL recovery and transaction-boundary fault injection."""
from contextlib import closing
from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
import threading
import time
import unittest
from uuid import uuid4

from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from traffic_api import assessments
from traffic_api.models import (AssessmentQuarantine, CurrentStudyAssessment, StudyAssessment,
    VehicleTrack, Site, Camera, ModelVersion, AnalysisSession)
from traffic_api.persistence import TrackWriter
import test_assessment_persistence as persistence_fixture

fixture = persistence_fixture.fixture


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "explicit isolated PostgreSQL required")
class AssessmentRecoveryTests(unittest.TestCase):
    # Reuse isolated fixture setup without inheriting unrelated test methods.
    setUp = persistence_fixture.AssessmentPostgresTests.setUp
    tearDown = persistence_fixture.AssessmentPostgresTests.tearDown
    register = persistence_fixture.AssessmentPostgresTests.register
    frame = persistence_fixture.AssessmentPostgresTests.frame

    @staticmethod
    def wait_drained(writer, timeout=8):
        deadline=time.monotonic()+timeout
        while time.monotonic()<deadline:
            state=writer.snapshot()
            if state["pending"]==0:
                with closing(sqlite3.connect(writer.outbox_path)) as local:
                    if local.execute("SELECT COUNT(*) FROM track_outbox").fetchone()[0]==0:
                        return
            time.sleep(.02)
        raise AssertionError(f"Writer did not durably drain: {writer.snapshot()}")

    def frame_event(self):
        return dict(kind="frame",camera_id=str(self.camera),model_version_id=str(self.model),
            session_id=str(self.sid),frame_id=10,timestamp="2026-11-08T10:00:00Z",
            objects=[dict(track_id=7,label="car",confidence=.9,box=[0,0,1,1])])

    def assert_one_persisted_current(self):
        with self.factory() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(StudyAssessment)),1)
            self.assertEqual(str(db.scalar(select(CurrentStudyAssessment.event_id))),self.event["event_id"])
            self.assertEqual(db.scalar(select(VehicleTrack.observation_count)),1)
            self.assertEqual(db.scalar(select(CurrentStudyAssessment.assessment_revision)),1)

    def test_running_writer_recovers_real_postgres_after_unavailable_factory(self):
        available=threading.Event()
        def toggled_factory():
            if not available.is_set():
                raise OSError("deliberately unavailable isolated test adapter")
            return self.factory()
        self.writer._session_factory=toggled_factory
        self.writer.open()
        self.assertTrue(self.writer.register_assessment_context(**self.context))
        self.assertTrue(self.writer.submit_assessment(self.event))
        frame=self.frame_event()
        self.assertTrue(self.writer.submit_frame(self.camera,self.sid,frame["frame_id"],frame["timestamp"],frame["objects"]))
        deadline=time.monotonic()+3
        while time.monotonic()<deadline and self.writer.snapshot()["journal_pending"]!=3:
            time.sleep(.01)
        offline=self.writer.snapshot()
        self.assertEqual(offline["journal_pending"],3)
        self.assertEqual(offline["ingress_pending"],0)
        self.assertEqual(offline["assessments"]["sqlite_journaled"],1)
        with self.factory() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(StudyAssessment)),0)
        available.set()
        self.wait_drained(self.writer)
        self.assert_one_persisted_current()
        self.assertEqual(self.writer.snapshot()["assessments"]["sqlite_journaled"],0)
        self.assertEqual(self.writer.snapshot()["assessments"]["postgres_persisted"],1)

    def test_actual_sqlite_delete_failure_after_postgres_commit_restart_is_safe(self):
        class FailDeleteOnce(sqlite3.Connection):
            failed=False
            def executemany(connection,sql,parameters):
                if sql.lstrip().upper().startswith("DELETE FROM TRACK_OUTBOX") and not connection.failed:
                    connection.failed=True
                    raise sqlite3.OperationalError("injected local acknowledgement failure")
                return super().executemany(sql,parameters)
        # Provision the real journal, then own the connection for precise fault injection.
        self.writer.open();self.writer.close(2)
        path=self.writer.outbox_path
        with closing(sqlite3.connect(path,factory=FailDeleteOnce)) as local:
            self.writer._store_outbox(local,{"kind":"assessment_context","context":assessments.normalize_context(
                **self.context,detector_model_version_id=self.model)})
            self.writer._store_outbox(local,{"kind":"assessment","assessment":self.event})
            self.writer._store_outbox(local,self.frame_event())
            with self.assertRaisesRegex(sqlite3.OperationalError,"acknowledgement failure"):
                self.writer._replay(local)
            self.assertTrue(local.failed)
            self.assertEqual(local.execute("SELECT COUNT(*) FROM track_outbox").fetchone()[0],3)
            # A fresh PostgreSQL session proves commit preceded the failed local DELETE.
            self.assert_one_persisted_current()
        self.writer=TrackWriter("unused",path,session_factory=self.factory)
        self.writer.open()
        self.wait_drained(self.writer)
        self.assert_one_persisted_current()
        self.assertEqual(self.writer.snapshot()["journal_pending"],0)

    def test_global_session_revision_collision_on_another_track_is_quarantined(self):
        other,_=fixture(self.camera,self.sid,self.bundle,revision=1,track=8)
        self.writer.open()
        self.assertTrue(self.writer.register_assessment_context(**self.context))
        self.assertTrue(self.writer.submit_assessment(self.event))
        self.assertTrue(self.writer.submit_assessment(other))
        self.wait_drained(self.writer)
        with self.factory() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(StudyAssessment)),1)
            self.assertEqual(db.scalar(select(AssessmentQuarantine.reason)),"assessment_producer_revision_conflict")
            self.assertEqual(db.scalar(select(StudyAssessment.source_track_id)),7)

    def test_wrong_camera_bundle_and_provenance_rejected_by_live_ingress(self):
        self.writer.open()
        self.assertTrue(self.writer.register_assessment_context(**self.context))
        for field,value in (("camera_id",str(uuid4())),("bundle_id",str(uuid4())),
                ("provenance",{**self.event["provenance"],"classifier_sha256":"b"*64})):
            self.assertFalse(self.writer.submit_assessment({**self.event,field:value}))
        self.assertTrue(self.writer.submit_assessment(self.event))
        self.wait_drained(self.writer)
        with self.factory() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(StudyAssessment)),1)
        self.assertEqual(self.writer.snapshot()["assessments"]["dropped_count"],3)

    def test_database_rejects_cross_camera_delivery_and_current_projection(self):
        with self.factory() as db:
            self.register(db);self.frame(db);assessments.apply_assessment(db,self.event);db.commit()
            camera=Camera(site_id=db.scalar(select(Site.id)),name="other-camera",media_path="other-camera")
            db.add(camera);db.flush()
            sid=uuid4()
            db.add(AnalysisSession(id=sid,camera_id=camera.id,model_version_id=self.model,
                started_at=datetime.now(timezone.utc)))
            db.flush()
            other=VehicleTrack(camera_id=camera.id,session_id=sid,source_track_id=7,model_version_id=self.model,
                vehicle_class_code="CAR",observed_label="car",started_at=datetime.now(timezone.utc))
            db.add(other);db.flush()
            for table in ("assessment_deliveries","current_study_assessments"):
                with self.assertRaises(DBAPIError) as raised:
                    with db.begin_nested():
                        db.execute(text(f"UPDATE {table} SET track_id=:track WHERE event_id=:event"),
                            {"track":other.id,"event":self.event["event_id"]})
                self.assertIn("assessment attachment identity mismatch",str(raised.exception.orig))
            db.commit()
            self.assertNotEqual(db.scalar(select(CurrentStudyAssessment.track_id)),other.id)


if __name__=="__main__":unittest.main()
