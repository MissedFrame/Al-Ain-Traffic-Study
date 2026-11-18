"""Independent protocol/storage regressions; all PostgreSQL writes use owned schemas."""
from copy import deepcopy
from contextlib import closing, contextmanager
import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from uuid import uuid4

from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import delete, event, insert, inspect, select, text, update
from sqlalchemy.exc import DBAPIError

from postgres_test_helper import isolated_postgres_schema
from study_tools.speed_tracker import SpeedTracker
from traffic_api.live_speed import (
    create_live_speed_router, summary,
    validate_measurement, validate_source_time, validate_speed,
)
from traffic_api.models import Base, Camera, ModelVersion, Site, SpeedMeasurement
from traffic_api.persistence import TrackWriter
from traffic_api.analysis import AnalysisSupervisor


NOW = datetime(2026, 11, 12, 12, tzinfo=timezone.utc)


def rehash(row):
    row['payload_sha256'] = hashlib.sha256(json.dumps(
        {k: v for k, v in row.items() if k != 'payload_sha256'},
        sort_keys=True, separators=(',', ':'), allow_nan=False,
    ).encode()).hexdigest()
    return row


def traversal(camera_id, session_id, *, seconds=1, reverse=False, distance=10, track=1):
    """Fixture uses the real producer; arithmetic expectations are stated in tests."""
    engine = SpeedTracker({
        'id': 'independent-test-section', 'version': 1, 'distance_m': distance,
        'gate_a': [[.1, .3], [.9, .3]], 'gate_b': [[.1, .7], [.9, .7]],
        'max_gap_s': 10, 'max_traversal_s': 30,
    })
    points = (.8, .6, .4, .2) if reverse else (.2, .4, .6, .8)
    records = []
    for frame, y in enumerate(points, 1):
        clock = {'epoch': 'test-source', 'pts': (frame - 1) * seconds * 24000,
                 'time_base_num': 1, 'time_base_den': 24000}
        result = engine.observe_frame(
            camera_id=str(camera_id), session_id=str(session_id), frame_id=frame,
            source_time=clock, boxes=[{
                'track_id': f'{session_id}:{track}', 'label': 'car',
                'box': [.45, y - .05, .55, y], 'observed': True, 'confirmed': True,
            }],
        )
        records.extend(result['measurements'])
    if len(records) != 1:
        raise AssertionError('Fixture must produce one completed traversal')
    return json.loads(json.dumps(records[0])), json.loads(json.dumps(result))


def event_for(camera, model, sid, **fixture_options):
    measurement, speed = traversal(camera, sid, **fixture_options)
    clock = deepcopy(measurement['crossings'][1]['after']['source_time'])
    return {
        'kind': 'frame', 'camera_id': str(camera), 'model_version_id': str(model),
        'session_id': str(sid), 'frame_id': 4, 'timestamp': NOW.isoformat(),
        'objects': [], 'source_time': clock, 'speed': speed,
    }


def create_outbox(connection):
    connection.execute('CREATE TABLE track_outbox ('
                       'id INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT NOT NULL, created_at TEXT NOT NULL)')
    connection.commit()


class LiveSpeedProtocolTests(unittest.TestCase):
    def setUp(self):
        self.camera, self.sid = uuid4(), uuid4()
        self.row, self.speed = traversal(self.camera, self.sid)

    def test_canonical_numeric_source_clock_is_preserved_without_legacy_string(self):
        clock = {'epoch': 'test-source', 'pts': 2**60 + 23999,
                 'time_base_num': 1, 'time_base_den': 24000}
        result = validate_source_time(clock)
        self.assertEqual(result['pts'], 2**60 + 23999)
        self.assertEqual({k: result[k] for k in clock}, clock)
        self.assertIsNot(result, clock)

    def test_source_clock_rejects_boolean_overflow_conflict_and_unknown_fields(self):
        valid = {'epoch': 'source', 'pts': 24000, 'time_base': '1/24000',
                 'time_base_num': 1, 'time_base_den': 24000}
        for changes in ({'pts': True}, {'pts': 2**63}, {'time_base_den': 0},
                        {'time_base_num': True}, {'time_base': '1/90000'},
                        {'epoch': ''}, {'relative_seconds': float('inf')}, {'unexpected': 1}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_source_time(valid | changes)

    def test_speed_protocol_rejects_oversized_metadata(self):
        oversized = deepcopy(self.speed)
        oversized['diagnostics'] = [{'reason': 'x' * 262144}]
        with self.assertRaisesRegex(ValueError, 'exceeds limit'):
            validate_speed(oversized, session_id=str(self.sid), frame_id=4)

    def test_real_engine_evidence_has_independently_known_speed_and_round_trips(self):
        # Gates are crossed halfway between 0/1s and 2/3s: 10m / 2s * 3.6 = 18km/h.
        self.assertAlmostEqual(self.row['elapsed_seconds'], 2)
        self.assertAlmostEqual(self.row['speed_kmh'], 18)
        validated = validate_measurement(self.row, camera_id=self.camera, session_id=self.sid, frame_id=4)
        self.assertEqual(validated, self.row)
        self.assertIsNot(validated, self.row)
        self.assertTrue(validated['test_only'])
        self.assertFalse(validated['field_accepted'])

    def test_measurement_rejects_forged_identity_acceptance_arithmetic_and_digest(self):
        for changes in ({'camera_id': str(uuid4())}, {'session_id': str(uuid4())},
                        {'track_id': f'{uuid4()}:1'}, {'field_accepted': True},
                        {'test_only': False}, {'speed_kmh': 19}, {'elapsed_seconds': True},
                        {'speed_kmh': float('nan')}, {'label': 'person'},
                        {'direction': 'sideways'}, {'unexpected': 'metadata'}, {'payload_sha256': '0' * 64}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_measurement(self.row | changes, camera_id=self.camera, session_id=self.sid, frame_id=4)

    def test_measurement_rejects_future_frames_and_wrong_source_epoch(self):
        with self.assertRaisesRegex(ValueError, 'Future crossing'):
            validate_measurement(self.row, frame_id=3)
        clock = deepcopy(self.row['crossings'][1]['after']['source_time'])
        clock['epoch'] = 'reconnected-source'
        with self.assertRaisesRegex(ValueError, 'clock mismatch'):
            validate_measurement(self.row, frame_id=4, source_time=clock)

    def test_speed_envelope_rejects_duplicate_completed_measurements(self):
        speed = deepcopy(self.speed)
        speed['measurements'] *= 2
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            validate_speed(speed, session_id=str(self.sid), frame_id=4)

    def test_speed_envelope_preserves_matching_configured_camera_identity(self):
        speed = deepcopy(self.speed) | {'camera_id': str(self.camera)}
        result = validate_speed(speed, camera_id=self.camera, session_id=str(self.sid), frame_id=4)
        self.assertEqual(result['camera_id'], str(self.camera))
        self.assertEqual(result['measurements'], [self.row])

    def test_speed_envelope_rejects_wrong_camera_even_without_completed_measurements(self):
        speed = {'state': 'disabled', 'field_accepted': False, 'measurements': [],
                 'tracks': {}, 'diagnostics': [], 'camera_id': str(uuid4())}
        with self.assertRaisesRegex(ValueError, 'camera mismatch'):
            validate_speed(speed, camera_id=self.camera, session_id=str(self.sid), frame_id=4)

    def test_speed_envelope_rejects_invalid_camera_types_and_uuid_strings(self):
        for camera in (None, True, 1, 1.5, [], {}, '', 'not-a-uuid'):
            speed = deepcopy(self.speed) | {'camera_id': camera}
            with self.subTest(camera=camera), self.assertRaises(ValueError):
                validate_speed(speed, camera_id=self.camera, session_id=str(self.sid), frame_id=4)

    def test_malformed_track_metadata_is_a_validation_error(self):
        speed = deepcopy(self.speed)
        speed['tracks'] = {f'{self.sid}:1': []}
        with self.assertRaises(ValueError):
            validate_speed(speed, session_id=str(self.sid), frame_id=4)

    def test_track_reason_rejects_numeric_values_that_break_display(self):
        speed = deepcopy(self.speed)
        speed['tracks'][f'{self.sid}:1']['reason'] = 1
        with self.assertRaises(ValueError):
            validate_speed(speed, session_id=str(self.sid), frame_id=4)

    def test_malformed_crossing_metadata_is_a_validation_error(self):
        for crossings in ([None, None], [[], []], [{'gate': 'a', 'before': None}, {'gate': 'b'}]):
            with self.subTest(crossings=crossings), self.assertRaises((ValueError, TypeError, KeyError)):
                validate_measurement(self.row | {'crossings': crossings})

    def test_rehashed_measurement_cannot_claim_accepted_quality(self):
        row = rehash(self.row | {'quality': 'accepted'})
        with self.assertRaises(ValueError):
            validate_measurement(row)

    def test_supervisor_accepts_speed_stage_and_forwards_clock_and_evidence(self):
        with tempfile_directory() as directory:
            delivered = []
            supervisor = AnalysisSupervisor(
                python_path=directory / 'unused-python', worker_path=directory / 'unused-worker',
                weights_path=directory / 'unused-weights', source_url='unused-test-source',
                log_dir=directory, source_available=lambda: False,
                speed_camera_id=str(self.camera), frame_consumer=delivered.append,
            )
            clock = deepcopy(self.row['crossings'][1]['after']['source_time'])
            message = {
                'type': 'frame', 'session_id': str(self.sid), 'frame_id': 4,
                'timestamp': NOW.isoformat(), 'width': 1280, 'height': 720,
                'inference_ms': 12.5, 'inference_fps': 5., 'objects': [],
                'image_jpeg_base64': base64.b64encode(b'\xff\xd8test-only\xff\xd9').decode(),
                'stages_ms': {'forward': 10., 'tracking': 2., 'speed': .5},
                'source_time': clock, 'speed': self.speed,
            }
            frame = supervisor._validate_frame(message, str(self.sid))
            self.assertIsNotNone(frame)
            self.assertEqual(frame['stages_ms']['speed'], .5)
            self.assertEqual(frame['source_time'], clock)
            self.assertEqual(frame['speed']['measurements'], [self.row])
            supervisor._session_id = str(self.sid)
            supervisor._worker_ready = supervisor._desired_running = True
            supervisor._record_frame(None, str(self.sid), frame)
            self.assertEqual(len(delivered), 1)
            self.assertEqual(delivered[0]['source_time'], clock)
            self.assertEqual(delivered[0]['speed']['measurements'], [self.row])
            self.assertNotIn('image_jpeg_base64', delivered[0])

    def test_zero_sample_and_linear_p85_use_one_population(self):
        empty = summary([])
        self.assertEqual(empty['sample_count'], 0)
        self.assertIsNone(empty['mean_kmh'])
        self.assertIsNone(empty['p85_kmh'])
        result = summary([SimpleNamespace(speed_kmh=value) for value in (30, 10, 20)])
        self.assertEqual(result['sample_count'], 3)
        self.assertEqual(result['mean_kmh'], 20)
        self.assertAlmostEqual(result['p85_kmh'], 27)
        self.assertTrue(result['test_only'])
        self.assertFalse(result['field_accepted'])

    def test_outbox_retains_full_evidence_and_raw_clock_without_images(self):
        with tempfile_directory() as directory:
            writer = TrackWriter('unused', directory / 'outbox.sqlite')
            writer.prepare_capture(self.camera, uuid4())
            clock = deepcopy(self.row['crossings'][1]['after']['source_time'])
            self.assertTrue(writer.submit_frame(self.camera, self.sid, 4, NOW, [],
                                                source_time=clock, speed=self.speed))
            event = writer._queue.get_nowait()
            with closing(sqlite3.connect(directory / 'outbox.sqlite')) as connection:
                create_outbox(connection)
                writer._store_outbox(connection, event)
                saved = json.loads(connection.execute('SELECT payload FROM track_outbox').fetchone()[0])
            self.assertEqual(saved['source_time'], clock)
            self.assertEqual(saved['speed']['measurements'], [self.row])
            self.assertNotIn('image_jpeg_base64', saved)


@contextmanager
def tempfile_directory():
    with TemporaryDirectory() as directory:
        yield Path(directory)


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), 'explicit isolated PostgreSQL required')
class LiveSpeedPostgresTests(unittest.TestCase):
    def setUp(self):
        self.schema_context = isolated_postgres_schema()
        self.schema, self.engine, self.factory = self.schema_context.__enter__()
        self.addCleanup(self.schema_context.__exit__, None, None, None)
        with self.factory() as db:
            site = Site(name='Independent speed tests', timezone_name='Asia/Dubai')
            model = ModelVersion(version=f'speed-{uuid4()}', weights_ref='test-only', license_id='test', settings={})
            db.add_all([site, model]); db.flush()
            camera = Camera(site_id=site.id, name='Test camera', media_path=f'test-{uuid4()}')
            other = Camera(site_id=site.id, name='Other test camera', media_path=f'test-{uuid4()}')
            db.add_all([camera, other]); db.commit()
            self.camera, self.other_camera, self.model = camera.id, other.id, model.id
        self.sid = uuid4()
        self.event = event_for(self.camera, self.model, self.sid)

    def apply(self, event):
        with tempfile_directory() as directory:
            writer = TrackWriter('unused', directory / 'unused.sqlite', session_factory=self.factory)
            with self.factory() as db:
                writer._apply(db, event)
                db.commit()

    def rows(self):
        with self.factory() as db:
            return db.scalars(select(SpeedMeasurement)).all()

    def test_same_event_retry_is_one_population_member_with_exact_jsonb_evidence(self):
        self.apply(self.event)
        self.apply(deepcopy(self.event))
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0].speed_kmh, 18)
        self.assertEqual(rows[0].evidence, self.event['speed']['measurements'][0])
        self.assertEqual(rows[0].evidence['crossings'][1]['after']['source_time']['pts'], 72000)

    def test_same_id_changed_evidence_is_rejected_on_later_frame(self):
        self.apply(self.event)
        conflict = deepcopy(self.event)
        conflict['frame_id'] = 5
        conflict['speed']['measurements'][0]['limitations'].append('different-evidence')
        rehash(conflict['speed']['measurements'][0])
        with self.assertRaisesRegex(ValueError, 'Immutable speed measurement conflict'):
            self.apply(conflict)
        self.assertEqual(len(self.rows()), 1)

    def test_same_frame_retry_cannot_hide_changed_immutable_measurement(self):
        self.apply(self.event)
        conflict = deepcopy(self.event)
        conflict['speed']['measurements'][0]['limitations'].append('different-evidence')
        rehash(conflict['speed']['measurements'][0])
        with self.assertRaisesRegex(ValueError, 'Immutable speed measurement conflict'):
            self.apply(conflict)

    def test_outage_journal_reopen_and_commit_before_delete_retry(self):
        def unavailable():
            raise OSError('simulated isolated boundary outage')

        with tempfile_directory() as directory:
            path = directory / 'outbox.sqlite'
            writer = TrackWriter('unused', path, session_factory=unavailable)
            with closing(sqlite3.connect(path)) as connection:
                create_outbox(connection)
                writer._store_outbox(connection, deepcopy(self.event))
                with self.assertRaisesRegex(OSError, 'boundary outage'):
                    writer._replay(connection)
                self.assertEqual(connection.execute('SELECT count(*) FROM track_outbox').fetchone()[0], 1)
            # New writer and SQLite connection represent an application restart.
            recovered = TrackWriter('unused', path, session_factory=self.factory)
            with closing(sqlite3.connect(path)) as connection:
                # Commit in PG before SQLite acknowledgement emulates the crash boundary.
                self.apply(self.event)
                recovered._replay(connection)
                self.assertEqual(connection.execute('SELECT count(*) FROM track_outbox').fetchone()[0], 0)
            self.assertEqual(len(self.rows()), 1)
            self.assertEqual(self.rows()[0].evidence, self.event['speed']['measurements'][0])

    def assert_database_immutable(self):
        for statement in (update(SpeedMeasurement).values(speed_kmh=99), delete(SpeedMeasurement)):
            with self.subTest(operation=str(statement)), self.factory() as db:
                with self.assertRaises(DBAPIError):
                    db.execute(statement)
                    db.flush()

    def test_database_rejects_update_and_delete_of_immutable_evidence(self):
        self.apply(self.event)
        self.assert_database_immutable()

    def test_scoped_api_excludes_other_camera_session_revision_and_direction(self):
        # Requested population 18, 9, 6 => mean 11, P85 15.3 by linear interpolation.
        for seconds, track in ((1, 1), (2, 2), (3, 3)):
            event = event_for(self.camera, self.model, self.sid, seconds=seconds, track=track)
            event['frame_id'] = track + 3
            self.apply(event)
        for camera, sid, options in (
            (self.other_camera, uuid4(), {}), (self.camera, uuid4(), {}),
            (self.camera, self.sid, {'reverse': True, 'track': 4}),
            (self.camera, self.sid, {'distance': 20, 'track': 5}),
        ):
            event = event_for(camera, self.model, sid, **options)
            event['frame_id'] = 20 + options.get('track', 0)
            self.apply(event)
        app = FastAPI(); app.include_router(create_live_speed_router(self.factory))
        calculation = self.event['speed']['measurements'][0]['calibration']['calculation_sha256']
        params = {'session_id': str(self.sid), 'calculation_sha256': calculation, 'direction': 'a_to_b'}
        with TestClient(app) as client:
            response = client.get(f'/api/cameras/{self.camera}/speed-measurements', params=params)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.headers['cache-control'], 'no-store')
            payload = response.json()
            self.assertEqual(payload['summary']['sample_count'], 3)
            self.assertAlmostEqual(payload['summary']['mean_kmh'], 11)
            self.assertAlmostEqual(payload['summary']['p85_kmh'], 15.3)
            self.assertEqual(len(payload['measurements']), 3)
            scalar = client.get(f'/api/cameras/{self.camera}/speed-measurements',
                                params=params | {'summary_only': 'true'})
            self.assertEqual(scalar.status_code, 200, scalar.text)
            self.assertEqual(scalar.headers['cache-control'], 'no-store')
            self.assertEqual(scalar.json(), payload | {'measurements': []})
            self.assertEqual(set(scalar.json()), {'summary', 'scope', 'measurements'})
            for summary_only in ('false', 'true'):
                empty_response = client.get(f'/api/cameras/{self.camera}/speed-measurements',
                    params=params | {'session_id': str(uuid4()), 'summary_only': summary_only})
                self.assertEqual(empty_response.status_code, 200, empty_response.text)
                empty = empty_response.json()
                self.assertEqual(empty['summary']['sample_count'], 0)
                self.assertIsNone(empty['summary']['mean_kmh'])
                self.assertIsNone(empty['summary']['p85_kmh'])
                self.assertEqual(empty['measurements'], [])
            # Removing direction deliberately includes the reverse traversal,
            # while other camera/session/calculation rows remain excluded.
            unfiltered = {k: v for k, v in params.items() if k != 'direction'}
            detail = client.get(f'/api/cameras/{self.camera}/speed-measurements', params=unfiltered).json()
            scalar = client.get(f'/api/cameras/{self.camera}/speed-measurements',
                                params=unfiltered | {'summary_only': 'true'}).json()
            self.assertEqual(scalar, detail | {'measurements': []})
            self.assertEqual(scalar['summary']['sample_count'], 4)
            self.assertAlmostEqual(scalar['summary']['mean_kmh'], 12.75)
            self.assertAlmostEqual(scalar['summary']['p85_kmh'], 18)

    def test_summary_only_query_does_not_load_crossing_evidence(self):
        self.apply(self.event)
        app = FastAPI(); app.include_router(create_live_speed_router(self.factory))
        statements = []
        def capture(connection, cursor, statement, parameters, context, executemany):
            statements.append(statement)
        event.listen(self.engine, 'before_cursor_execute', capture)
        try:
            calculation = self.event['speed']['measurements'][0]['calibration']['calculation_sha256']
            with TestClient(app) as client:
                response = client.get(f'/api/cameras/{self.camera}/speed-measurements', params={
                    'session_id': str(self.sid), 'calculation_sha256': calculation,
                    'direction': 'a_to_b', 'summary_only': 'true',
                })
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()['measurements'], [])
            self.assertEqual(response.json()['summary']['sample_count'], 1)
            selected = [sql.partition('FROM')[0] for sql in statements
                        if sql.lstrip().upper().startswith('SELECT') and 'speed_measurements' in sql]
            self.assertEqual(len(selected), 1)
            self.assertIn('speed_measurements.speed_kmh', selected[0])
            self.assertNotIn('evidence', selected[0])
        finally:
            event.remove(self.engine, 'before_cursor_execute', capture)

    def test_summary_only_accepts_ten_thousand_and_rejects_larger_population_like_detail(self):
        self.apply(self.event)
        seed = self.rows()[0]
        shared = {column.name: getattr(seed, column.name)
                  for column in SpeedMeasurement.__table__.columns if column.name != 'created_at'}
        # All cap fixtures retain actual, independently generated producer evidence;
        # bulk insertion only avoids exercising the frame watermark 10,000 times.
        with self.factory() as db:
            batch = []
            for track in range(2, 10001):
                row, _ = traversal(self.camera, self.sid, track=track)
                batch.append(shared | {'id': row['measurement_id'], 'source_track_id': track,
                                        'evidence': row, 'payload_sha256': row['payload_sha256']})
                if len(batch) == 500:
                    db.execute(insert(SpeedMeasurement), batch); batch = []
            if batch:
                db.execute(insert(SpeedMeasurement), batch)
            db.commit()
        app = FastAPI(); app.include_router(create_live_speed_router(self.factory))
        params = {'session_id': str(self.sid), 'direction': 'a_to_b',
                  'calculation_sha256': shared['calculation_sha256'], 'summary_only': 'true'}
        with TestClient(app) as client:
            response = client.get(f'/api/cameras/{self.camera}/speed-measurements', params=params)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()['summary']['sample_count'], 10000)
            self.assertAlmostEqual(response.json()['summary']['mean_kmh'], 18)
            self.assertAlmostEqual(response.json()['summary']['p85_kmh'], 18)
            self.assertEqual(response.json()['measurements'], [])
            row, _ = traversal(self.camera, self.sid, track=10001)
            with self.factory() as db:
                db.execute(insert(SpeedMeasurement), [shared | {
                    'id': row['measurement_id'], 'source_track_id': 10001,
                    'evidence': row, 'payload_sha256': row['payload_sha256'],
                }]); db.commit()
            for summary_only in ('false', 'true'):
                with self.subTest(summary_only=summary_only):
                    response = client.get(f'/api/cameras/{self.camera}/speed-measurements',
                                          params=params | {'summary_only': summary_only})
                    self.assertEqual(response.status_code, 422, response.text)
                    self.assertIn('Scope exceeds diagnostic limit', response.json()['detail'])

    def test_additive_speed_migration_preserves_populated_legacy_tables(self):
        backend = Path(__file__).resolve().parents[1]
        config = Config(str(backend / 'alembic.ini'))
        config.set_main_option('script_location', str(backend / 'migrations'))
        script = ScriptDirectory.from_config(config)
        revision = script.get_revision('f810ab3d9624')
        self.assertEqual(revision.down_revision, 'e7f9012c8532')
        with self.engine.begin() as connection:
            self.assertEqual(connection.scalar(text('SELECT current_schema()')), self.schema)
            # Remove ONLY the empty speed table inside this owned schema, then apply
            # the frozen additive revision to the already populated predecessor schema.
            self.assertEqual(connection.scalar(select(text('count(*)')).select_from(SpeedMeasurement)), 0)
            SpeedMeasurement.__table__.drop(connection)
            tables = inspect(connection).get_table_names()
            def fingerprint():
                return {table: connection.execute(text(
                    f'SELECT row_to_json(t)::text FROM "{table}" t ORDER BY row_to_json(t)::text'
                )).scalars().all() for table in tables}
            before = fingerprint()
            MigrationContext.configure(connection).stamp(script, revision.down_revision)
            with EnvironmentContext(config, script, fn=lambda current, context: script._upgrade_revs(revision.revision, current)) as context:
                context.configure(connection=connection, target_metadata=Base.metadata)
                with context.begin_transaction():
                    context.run_migrations()
            self.assertIn('speed_measurements', inspect(connection).get_table_names())
            self.assertEqual(fingerprint(), before)
            frozen_f8_columns = {'id','camera_id','session_id','source_track_id','source_epoch','calibration_id',
                'calculation_sha256','direction','observed_label','speed_kmh','elapsed_seconds',
                'payload_sha256','evidence','created_at'}
            self.assertEqual({column['name'] for column in inspect(connection).get_columns('speed_measurements')}, frozen_f8_columns)
            # Populate genuine f8 evidence BEFORE the actual next migration; no ORM
            # with new columns is used against the historical fourteen-column table.
            legacy_sid = uuid4()
            legacy_measurement, _ = traversal(self.camera, legacy_sid, track=999)
            connection.execute(text('INSERT INTO analysis_sessions(id,camera_id,model_version_id,started_at) '
                'VALUES (:id,:camera,:model,:started)'),
                {'id': legacy_sid, 'camera': self.camera, 'model': self.model, 'started': NOW})
            connection.execute(text('INSERT INTO speed_measurements('
                'id,camera_id,session_id,source_track_id,source_epoch,calibration_id,calculation_sha256,'
                'direction,observed_label,speed_kmh,elapsed_seconds,payload_sha256,evidence) VALUES ('
                ':id,:camera,:session,:track,:epoch,:calibration,:calculation,:direction,:label,:speed,:elapsed,'
                ':payload,CAST(:evidence AS JSONB))'),
                {'id': legacy_measurement['measurement_id'], 'camera': self.camera, 'session': legacy_sid,
                 'track': 999, 'epoch': legacy_measurement['source_epoch'],
                 'calibration': legacy_measurement['calibration_id'],
                 'calculation': legacy_measurement['calibration']['calculation_sha256'],
                 'direction': legacy_measurement['direction'], 'label': legacy_measurement['label'],
                 'speed': legacy_measurement['speed_kmh'], 'elapsed': legacy_measurement['elapsed_seconds'],
                 'payload': legacy_measurement['payload_sha256'], 'evidence': json.dumps(legacy_measurement, allow_nan=False)})
            legacy_before = connection.execute(text('SELECT to_jsonb(s) FROM speed_measurements s WHERE id=:id'),
                {'id': legacy_measurement['measurement_id']}).scalar_one()
            other_tables_before = fingerprint()
            timing_revision = script.get_revision('0a9c72de4b61')
            self.assertEqual(timing_revision.down_revision, 'f810ab3d9624')
            with EnvironmentContext(config, script, fn=lambda current, context: script._upgrade_revs(timing_revision.revision, current)) as context:
                context.configure(connection=connection, target_metadata=Base.metadata)
                with context.begin_transaction():
                    context.run_migrations()
            projection_columns = {'observed_at','observation_timing','observation_timing_sha256'}
            self.assertEqual({column['name'] for column in inspect(connection).get_columns('speed_measurements')},
                             frozen_f8_columns | projection_columns)
            self.assertEqual(fingerprint(), other_tables_before)
            legacy_after = connection.execute(text("SELECT to_jsonb(s)-ARRAY['observed_at','observation_timing',"
                "'observation_timing_sha256'] FROM speed_measurements s WHERE id=:id"),
                {'id': legacy_measurement['measurement_id']}).scalar_one()
            self.assertEqual(legacy_after, legacy_before)
            null_state = connection.execute(text('SELECT observed_at IS NULL, observation_timing IS NULL, '
                'observation_timing_sha256 IS NULL FROM speed_measurements WHERE id=:id'),
                {'id': legacy_measurement['measurement_id']}).one()
            self.assertEqual(tuple(null_state), (True, True, True))
        self.apply(self.event)
        retained = self.rows()
        self.assertEqual({row.id for row in retained}, {legacy_measurement['measurement_id'],
            self.event['speed']['measurements'][0]['measurement_id']})
        self.assertEqual(next(row.evidence for row in retained if row.id == legacy_measurement['measurement_id']), legacy_measurement)
        self.assert_database_immutable()


if __name__ == '__main__':
    unittest.main()
