"""Real Alembic chain checks, confined to verified disposable schemas."""
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import unittest
from uuid import uuid4

from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, select, text, update
from sqlalchemy.exc import DBAPIError

from postgres_test_helper import isolated_postgres_schema
from traffic_api.models import (AnalysisSession, Base, Camera, CountingLine, ModelVersion, PassageEvent,
                                PassageSession, Site, VehicleTrack)
from traffic_api.passage_engine import config_sha256, context_sha256


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), 'explicit isolated PostgreSQL required')
class PassageMigrationTests(unittest.TestCase):
    @staticmethod
    def migrate(connection, target, *, downgrade=False):
        backend = Path(__file__).resolve().parents[1]
        config = Config(str(backend / 'alembic.ini'))
        config.set_main_option('script_location', str(backend / 'migrations'))
        script = ScriptDirectory.from_config(config)
        revisions = script._downgrade_revs if downgrade else script._upgrade_revs
        # env.py is deliberately bypassed: this connection pins the test schema.
        with EnvironmentContext(config, script, fn=lambda revision, context:revisions(target, revision)) as context:
            context.configure(connection=connection, target_metadata=Base.metadata)
            context.run_migrations()

    def test_additive_chain_preserves_legacy_rows_and_enforces_immutable_new_history(self):
        with isolated_postgres_schema() as (schema, engine, factory):
            with engine.begin() as connection:
                self.assertTrue(schema.startswith('test_traffic_'))
                self.assertEqual(connection.scalar(text('SELECT current_schema()')), schema)
                Base.metadata.drop_all(connection)
                for function in ('assessment_check_attachment', 'assessment_check_event_context', 'assessment_reject_mutation'):
                    connection.execute(text(f'DROP FUNCTION {function}()'))
                self.migrate(connection, 'b5c9d021a630')
            now = datetime(2026, 11, 9, tzinfo=timezone.utc)
            with factory() as db:
                site = Site(name='Legacy passage test')
                model = ModelVersion(version='legacy-model', weights_ref='fixture', license_id='test', settings={'legacy':True})
                db.add_all([site, model]); db.flush()
                camera = Camera(site_id=site.id, name='Legacy camera', media_path='fixture')
                db.add(camera); db.flush()
                sid = uuid4()
                db.add(AnalysisSession(id=sid, camera_id=camera.id, model_version_id=model.id, started_at=now)); db.flush()
                track = VehicleTrack(camera_id=camera.id, session_id=sid, source_track_id=1, model_version_id=model.id,
                                     vehicle_class_code='CAR', observed_label='car', started_at=now, observation_count=3)
                db.add(track); db.commit()
                camera_id, track_id = camera.id, track.id
            old_tables = inspect(engine).get_table_names()

            def fingerprints(connection):
                result = {}
                for table in old_tables:
                    if table == 'alembic_version':
                        continue
                    rows = connection.execute(text(
                        f'SELECT row_to_json(t)::text FROM "{table}" t ORDER BY row_to_json(t)::text')).scalars().all()
                    result[table] = (len(rows), hashlib.sha256('\n'.join(rows).encode()).hexdigest())
                return result

            with engine.begin() as connection:
                before = fingerprints(connection)
                # The passage roundtrip must not cross later forward-only history.
                self.migrate(connection, 'c6d8e012b741')
                self.assertEqual(fingerprints(connection), before)
                for table in ('counting_lines', 'passage_sessions', 'passage_track_states',
                              'passage_events', 'passage_coverage_buckets'):
                    self.assertEqual(connection.scalar(text(f'SELECT count(*) FROM {table}')), 0)
                self.migrate(connection, 'c6d8e012b741')
                self.assertEqual(fingerprints(connection), before)
            config = {'algorithm':'line_crossing_v1', 'anchor':'bottom_center', 'start':[0.1, 0.5], 'end':[0.9, 0.5],
                      'deadband':0.01, 'stable_observations':2, 'max_gap_seconds':0.5, 'timezone_name':'Asia/Dubai',
                      'positive_label':'Side 1 to Side 2', 'negative_label':'Side 2 to Side 1',
                      'eligible_labels':['car', 'motorcycle', 'bus', 'truck'], 'repeat_policy':'every_stable_crossing'}
            empty_context = {'version':1, 'lines':[]}
            with factory() as db:
                line = CountingLine(camera_id=camera_id, name='Immutable', version=1, enabled=True,
                                    config=config, config_sha256=config_sha256(config))
                db.add(line); db.flush()
                db.add(PassageSession(session_id=sid, context=empty_context, context_sha256=context_sha256(empty_context)))
                passage = PassageEvent(camera_id=camera_id, session_id=sid, line_id=line.id, track_id=track_id,
                    source_track_id=1, crossing_index=1, direction='negative_to_positive', crossed_at=now,
                    frame_before=1, frame_after=2, observed_label='car', context_sha256=context_sha256(empty_context))
                db.add(passage); db.commit()
                db.execute(update(CountingLine).where(CountingLine.id == line.id).values(enabled=False)); db.commit()
                for statement in (
                        update(CountingLine).where(CountingLine.id == line.id).values(config={**config, 'deadband':0.02}),
                        update(PassageSession).where(PassageSession.session_id == sid).values(context_sha256='b' * 64),
                        update(PassageEvent).where(PassageEvent.id == passage.id).values(observed_label='truck')):
                    with self.assertRaises(DBAPIError):
                        with db.begin_nested():
                            db.execute(statement)
                self.assertEqual(db.scalar(select(PassageEvent.observed_label)), 'car')
            with engine.begin() as connection:
                self.assertEqual(fingerprints(connection), before)
                self.migrate(connection, 'b5c9d021a630', downgrade=True)
                self.assertEqual(fingerprints(connection), before)
                self.migrate(connection, 'c6d8e012b741')
                self.assertEqual(fingerprints(connection), before)
                self.assertEqual(connection.scalar(text('SELECT count(*) FROM passage_events')), 0)


if __name__ == '__main__':
    unittest.main()
