"""Schema-boundary checks against metadata and the frozen Alembic chain."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
from threading import Barrier
import unittest
from uuid import UUID, uuid4

from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy import delete, inspect, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError

from postgres_test_helper import isolated_postgres_schema
from test_turning_api import PAYLOAD, app_for, seed
from traffic_api.models import (AnalysisSession, Base, Camera, TurningConfiguration, TurningCoverageBucket,
    TurningEvent, TurningSession, TurningTrackState, VehicleTrack, SpeedMeasurement)
from traffic_api.turning_intervals import day_bounds


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'),'explicit isolated PostgreSQL required')
class TurningSchemaTests(unittest.TestCase):
    @staticmethod
    def migrate(connection, target, downgrade=False):
        backend=Path(__file__).resolve().parents[1]
        config=Config(str(backend/'alembic.ini'));config.set_main_option('script_location',str(backend/'migrations'))
        script=ScriptDirectory.from_config(config)
        revisions=script._downgrade_revs if downgrade else script._upgrade_revs
        with EnvironmentContext(config,script,fn=lambda revision,context:revisions(target,revision)) as context:
            context.configure(connection=connection,target_metadata=Base.metadata);context.run_migrations()

    @staticmethod
    def fingerprints(connection, tables):
        result={}
        for table in tables:
            if table=='alembic_version':continue
            rows=connection.execute(text(f'SELECT row_to_json(t)::text FROM "{table}" t ORDER BY row_to_json(t)::text')).scalars().all()
            result[table]=(len(rows),hashlib.sha256('\n'.join(rows).encode()).hexdigest())
        return result

    def exercise_invariants(self, factory):
        ids=seed(factory)
        with TestClient(app_for(factory,{'running':False}),client=('127.0.0.1',50000)) as client:
            response=client.post(f"/api/cameras/{ids['camera_id']}/turning-configurations",json=PAYLOAD)
            self.assertEqual(response.status_code,201,response.text);config=response.json()['configuration']
        cid=UUID(config['id']);start,_=day_bounds(date(2026,11,10),'Asia/Dubai')
        def pinned(**changes):
            values=dict(session_id=ids['sid'],camera_id=ids['camera_id'],configuration_id=cid,
                config=config['config'],config_sha256=config['config_sha256'],timezone_name='Asia/Dubai')
            return TurningSession(**(values|changes))
        def movement(**changes):
            values=dict(camera_id=ids['camera_id'],session_id=ids['sid'],configuration_id=cid,track_id=ids['track_id'],
                source_track_id=1,occurrence_index=1,from_approach='north',to_approach='south',turn='through',
                observed_label='truck',entered_at=start,exited_at=start+timedelta(seconds=1),
                entry_frame_before=0,entry_frame_after=1,exit_frame_before=0,exit_frame_after=1,config_sha256=config['config_sha256'])
            return TurningEvent(**(values|changes))
        with factory() as db:
            for changes in ({'camera_id':ids['other_camera_id']},{'config_sha256':'b'*64},
                            {'config':config['config']|{'deadband':0.02}},{'timezone_name':'UTC'}):
                with self.assertRaises(DBAPIError):
                    with db.begin_nested():db.add(pinned(**changes));db.flush()
            db.add(pinned());db.flush()
            state=TurningTrackState(session_id=ids['sid'],configuration_id=cid,source_track_id=2,
                track_id=None,state={},last_seen_at=start)
            db.add(state);db.flush() # tentative identities legitimately have no VehicleTrack yet.
            with self.assertRaises(DBAPIError):
                with db.begin_nested():state.track_id=ids['track_id'];db.flush()
            event=movement();db.add(event);db.commit()
            # Exit label can differ from the track's first/last generic label; no retroactive class conversion.
            self.assertEqual(db.get(TurningEvent,event.id).observed_label,'truck')
            invalid=[{'camera_id':ids['other_camera_id']},{'config_sha256':'b'*64},{'source_track_id':2},
                     {'turn':'left'},{'entered_at':start+timedelta(seconds=1)},{'entry_frame_after':0},
                     {'exit_frame_after':0},{'occurrence_index':0},{'observed_label':'LV'}]
            for changes in invalid:
                with self.assertRaises(DBAPIError):
                    with db.begin_nested():db.add(movement(occurrence_index=2,**changes) if 'occurrence_index' not in changes else movement(**changes));db.flush()
            with self.assertRaises(IntegrityError):
                with db.begin_nested():db.add(movement());db.flush()
            # Every immutable table rejects both UPDATE and DELETE; enabled+updated_at is allowed.
            for statement in (
                update(TurningConfiguration).where(TurningConfiguration.id==cid).values(config_sha256='b'*64),
                delete(TurningConfiguration).where(TurningConfiguration.id==cid),
                update(TurningSession).where(TurningSession.session_id==ids['sid']).values(timezone_name='UTC'),
                delete(TurningSession).where(TurningSession.session_id==ids['sid']),
                update(TurningEvent).where(TurningEvent.id==event.id).values(observed_label='bus'),
                delete(TurningEvent).where(TurningEvent.id==event.id),
                update(AnalysisSession).where(AnalysisSession.id==ids['sid']).values(camera_id=ids['other_camera_id']),
                update(VehicleTrack).where(VehicleTrack.id==ids['track_id']).values(source_track_id=10)):
                with self.assertRaises(DBAPIError):
                    with db.begin_nested():db.execute(statement)
            db.execute(update(TurningConfiguration).where(TurningConfiguration.id==cid).values(enabled=False,updated_at=datetime.now(timezone.utc)))
            for changes in ({'camera_id':ids['other_camera_id']},{'bucket_start':start+timedelta(seconds=1)}, {'analysed_frames':0}):
                values=dict(session_id=ids['sid'],configuration_id=cid,camera_id=ids['camera_id'],bucket_start=start,analysed_frames=1)
                with self.assertRaises(DBAPIError):
                    with db.begin_nested():db.add(TurningCoverageBucket(**(values|changes)));db.flush()
            db.add(TurningCoverageBucket(session_id=ids['sid'],configuration_id=cid,camera_id=ids['camera_id'],bucket_start=start,analysed_frames=1))
            db.commit()
            with self.assertRaises(RuntimeError):
                with db.begin_nested():
                    db.add(movement(occurrence_index=2));db.flush();raise RuntimeError('rollback fixture')
            self.assertEqual(db.scalar(select(text('count(*)')).select_from(TurningEvent)),1)
        return ids, config

    def test_metadata_created_schema_enforces_invariants(self):
        with isolated_postgres_schema() as (_,engine,factory):self.exercise_invariants(factory)

    def test_alembic_chain_is_additive_and_same_invariants_survive_roundtrip(self):
        with isolated_postgres_schema() as (schema,engine,factory):
            with engine.begin() as connection:
                self.assertTrue(schema.startswith('test_traffic_'))
                self.assertEqual(connection.scalar(text('SELECT current_schema()')),schema)
                Base.metadata.drop_all(connection)
                # Only functions inside this verified disposable test schema.
                functions=connection.execute(text("SELECT proname FROM pg_proc JOIN pg_namespace n ON n.oid=pronamespace WHERE n.nspname=current_schema() AND pronargs=0")).scalars().all()
                for function in functions:
                    self.assertTrue(function.startswith(('assessment_','passage_','turning_'))
                                    or function in {'speed_reject_mutation', 'operator_review_reject_mutation',
                                                    'operator_review_check_target'})
                    connection.execute(text(f'DROP FUNCTION "{function}"()'))
                self.migrate(connection,'c6d8e012b741')
                old_tables=inspect(connection).get_table_names()
                before=self.fingerprints(connection,old_tables)
                # Test the turning revision, independent of later forward-only speed.
                self.migrate(connection,'e7f9012c8532')
                self.assertEqual(self.fingerprints(connection,old_tables),before)
            self.exercise_invariants(factory)
            with engine.begin() as connection:
                before=self.fingerprints(connection,old_tables)
                self.migrate(connection,'c6d8e012b741',True)
                self.assertEqual(self.fingerprints(connection,old_tables),before)
                self.migrate(connection,'e7f9012c8532')
                self.assertEqual(self.fingerprints(connection,old_tables),before)
                self.assertEqual(connection.scalar(text('SELECT count(*) FROM turning_events')),0)
                indexes=inspect(connection).get_indexes('turning_coverage_buckets')
                self.assertTrue(any(index['column_names']==['configuration_id','bucket_start'] for index in indexes))

    def test_speed_revision_rejects_downgrade_without_losing_durable_history(self):
        with isolated_postgres_schema() as (schema,engine,factory):
            with engine.begin() as connection:
                self.assertTrue(schema.startswith('test_traffic_'))
                self.assertEqual(connection.scalar(text('SELECT current_schema()')),schema)
                Base.metadata.drop_all(connection)
                functions=connection.execute(text("SELECT proname FROM pg_proc JOIN pg_namespace n ON n.oid=pronamespace WHERE n.nspname=current_schema() AND pronargs=0")).scalars().all()
                for function in functions:
                    self.assertTrue(function.startswith(('assessment_','passage_','turning_'))
                                    or function in {'speed_reject_mutation', 'operator_review_reject_mutation',
                                                    'operator_review_check_target'})
                    connection.execute(text(f'DROP FUNCTION "{function}"()'))
                self.migrate(connection,'f810ab3d9624')
            ids=seed(factory)
            with factory() as db:
                # Bind only columns present at f810, before the later observation-time migration.
                db.execute(SpeedMeasurement.__table__.insert().values(id='a'*64,camera_id=ids['camera_id'],session_id=ids['sid'],
                    source_track_id=1,source_epoch='migration-fixture',calibration_id='fixture',
                    calculation_sha256='b'*64,direction='a_to_b',observed_label='car',
                    speed_kmh=18,elapsed_seconds=2,payload_sha256='c'*64,
                    evidence={'test_only':True,'field_accepted':False}))
                db.commit()
            with engine.begin() as connection:
                tables=inspect(connection).get_table_names();before=self.fingerprints(connection,tables)
                with self.assertRaisesRegex(RuntimeError,'Speed history is durable'):
                    self.migrate(connection,'e7f9012c8532',True)
                self.assertEqual(connection.scalar(text('SELECT version_num FROM alembic_version')),'f810ab3d9624')
                self.assertEqual(connection.scalar(text('SELECT count(*) FROM speed_measurements')),1)
                self.assertEqual(self.fingerprints(connection,tables),before)

    def test_unique_enabled_camera_serializes_direct_concurrent_writes_across_names(self):
        with isolated_postgres_schema() as (_,engine,factory):
            ids=seed(factory)
            with TestClient(app_for(factory,{'running':False}),client=('127.0.0.1',50000)) as client:
                configurations=[]
                for name in ('A','B'):
                    response=client.post(f"/api/cameras/{ids['camera_id']}/turning-configurations",json=PAYLOAD|{'name':name})
                    self.assertEqual(response.status_code,201,response.text);configurations.append(UUID(response.json()['configuration']['id']))
            with factory() as db:db.execute(update(TurningConfiguration).values(enabled=False));db.commit()
            barrier=Barrier(2)
            def enable(cid):
                try:
                    with factory() as db:
                        barrier.wait(timeout=5)
                        db.execute(update(TurningConfiguration).where(TurningConfiguration.id==cid).values(enabled=True));db.commit()
                    return 'committed'
                except IntegrityError:return 'conflict'
            with ThreadPoolExecutor(max_workers=2) as pool:
                results=list(pool.map(enable,configurations))
            self.assertEqual(sorted(results),['committed','conflict'])
            with factory() as db:
                self.assertEqual(len(db.scalars(select(TurningConfiguration).where(TurningConfiguration.enabled.is_(True))).all()),1)


if __name__=='__main__':unittest.main()
