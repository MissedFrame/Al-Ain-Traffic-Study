"""Exercise real Alembic revision machinery only inside disposable test schemas."""
import hashlib
import os
from pathlib import Path
import unittest
from uuid import uuid4
from datetime import datetime, timezone

from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text, select
from sqlalchemy.exc import DBAPIError

from postgres_test_helper import isolated_postgres_schema
from traffic_api import assessments
from traffic_api.models import (Base, Site, Camera, ModelVersion, VehicleTrack, AnalysisSession,
    StudyAssessment, StudyClass, AssessmentDelivery, CurrentStudyAssessment)
from test_assessment_persistence import fixture


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "explicit isolated PostgreSQL required")
class AssessmentMigrationTests(unittest.TestCase):
    def test_populated_legacy_fingerprint_upgrade_constraints_and_reupgrade(self):
        with isolated_postgres_schema() as (schema, engine, factory):
            # Helper provisions an isolated schema. Rebuild ONLY this schema
            # from the actual legacy revisions, not ORM create_all semantics.
            with engine.begin() as connection:
                self.assertEqual(connection.scalar(text("SELECT current_schema()")),schema)
                self.assertEqual(connection.scalar(text("SELECT current_database()")),engine.url.database)
                self.assertTrue(schema.startswith("test_traffic_"))
                Base.metadata.drop_all(connection)
                connection.execute(text("DROP FUNCTION assessment_check_attachment()"))
                connection.execute(text("DROP FUNCTION assessment_check_event_context()"))
                connection.execute(text("DROP FUNCTION assessment_reject_mutation()"))
                self.migrate(connection,"a4b7c8d91e20")
            now=datetime(2026,11,8,tzinfo=timezone.utc)
            with factory() as db:
                site=Site(name="populated legacy site")
                model=ModelVersion(version="legacy-detector",weights_ref="legacy-local",license_id="test",settings={"legacy":True})
                db.add_all([site,model]);db.flush()
                camera=Camera(site_id=site.id,name="legacy-camera",media_path="legacy-path")
                db.add(camera);db.flush()
                sid=uuid4()
                db.add(AnalysisSession(id=sid,camera_id=camera.id,model_version_id=model.id,started_at=now,ended_at=now,end_reason="stopped"))
                db.flush()
                for index,code in enumerate(("LV","MV","HV","MOTORCYCLE","PERSON","BICYCLE","CAR","BUS","TRUCK")):
                    label={"PERSON":"person","BICYCLE":"bicycle","CAR":"car","BUS":"bus","TRUCK":"truck","MOTORCYCLE":"motorcycle"}.get(code)
                    db.add(VehicleTrack(camera_id=camera.id,model_version_id=model.id,vehicle_class_code=code,
                        observed_label=label,session_id=sid if label else None,source_track_id=index+1 if label else None,
                        started_at=now,ended_at=now,last_seen_at=now,confidence=.75,observation_count=3,
                        missed_frame_count=2,first_frame_id=10,last_frame_id=20,last_box=[.1,.2,.3,.4],
                        end_reason="stopped",trajectory_ref="relative/legacy.json"))
                db.commit()
                camera_id,model_id=camera.id,model.id
            old_tables=inspect(engine).get_table_names()
            def fingerprint(connection):
                hashes={}
                for table in old_tables:
                    if table=="alembic_version":continue
                    rows=connection.execute(text(f'SELECT row_to_json(t)::text FROM "{table}" t ORDER BY row_to_json(t)::text')).scalars().all()
                    hashes[table]=(len(rows),hashlib.sha256("\n".join(rows).encode()).hexdigest())
                return hashes
            with engine.begin() as connection:
                before=fingerprint(connection)
                # Scope this reversible roundtrip to assessment history; later
                # speed history intentionally rejects downgrade across its revision.
                self.migrate(connection,"b5c9d021a630")
                self.assertEqual(fingerprint(connection),before)
                self.assertEqual(connection.scalar(text("SELECT count(*) FROM study_assessments")),0)
                self.assertEqual(connection.execute(text("SELECT code FROM study_classes ORDER BY code")).scalars().all(),["HV","LV","MC","MV"])
                self.assertEqual(connection.scalar(text("SELECT count(*) FROM vehicle_classes WHERE code='MC'")),0)
                self.migrate(connection,"b5c9d021a630")
                self.assertEqual(fingerprint(connection),before)
            event,context=fixture(camera_id,sid,uuid4(),track=7)
            with factory() as db:
                assessments.apply_context(db,{**context,"detector_model_version_id":model_id})
                assessments.apply_assessment(db,event);db.commit()
                for status,study_class,label,constraint in (
                        ("unknown","LV","car","ck_assessment_status_class"),
                        ("classified",None,"car","ck_assessment_status_class"),
                        ("classified","MC","person","ck_assessment_generic_applicability"),
                        ("invalid",None,"car","ck_assessment_status")):
                    event_id=uuid4()
                    candidate={**event,"event_id":str(event_id),"assessment_revision":100,
                        "assessment_status":status,"study_class":study_class,"observed_label":label}
                    values=dict(event_id=event_id,camera_id=camera_id,session_id=sid,source_track_id=7,
                        source_frame_id=10,assessment_revision=100,assessment_status=status,study_class=study_class,
                        observed_label=label,completed_at=now,payload=candidate,payload_sha256="a"*64)
                    with self.assertRaises(DBAPIError) as raised:
                        with db.begin_nested():
                            db.add(StudyAssessment(**values));db.flush()
                    self.assertEqual(raised.exception.orig.diag.constraint_name,constraint)
                # Wrong source track cannot be attached through either mutable projection.
                other=db.scalar(select(VehicleTrack).where(VehicleTrack.source_track_id==9))
                with self.assertRaises(DBAPIError):
                    with db.begin_nested():
                        db.execute(text("UPDATE assessment_deliveries SET state='attached',track_id=:track WHERE event_id=:event"),
                            {"track":other.id,"event":event["event_id"]})
                with self.assertRaises(DBAPIError):
                    with db.begin_nested():
                        db.execute(text("DELETE FROM study_assessments WHERE event_id=:id"),{"id":event["event_id"]})
            # Explicitly exercise downgrade/re-upgrade in this disposable
            # schema; application rollout preserves history instead.
            with engine.begin() as connection:
                self.assertEqual(fingerprint(connection),before)
                self.migrate(connection,"a4b7c8d91e20",downgrade=True)
                self.assertEqual(fingerprint(connection),before)
                self.migrate(connection,"b5c9d021a630")
                self.assertEqual(fingerprint(connection),before)
                self.assertEqual(connection.scalar(text("SELECT count(*) FROM study_assessments")),0)

    @staticmethod
    def migrate(connection,target,downgrade=False):
        backend=Path(__file__).resolve().parents[1]
        config=Config(str(backend/"alembic.ini"))
        config.set_main_option("script_location",str(backend/"migrations"))
        script=ScriptDirectory.from_config(config)
        # Deliberately bypass env.py: it loads application .env and would
        # override a URL. This connection already pins the isolated search_path.
        revisions=script._downgrade_revs if downgrade else script._upgrade_revs
        with EnvironmentContext(config,script,fn=lambda rev,ctx:revisions(target,rev)) as context:
            context.configure(connection=connection,target_metadata=Base.metadata)
            context.run_migrations()


if __name__=="__main__":unittest.main()
