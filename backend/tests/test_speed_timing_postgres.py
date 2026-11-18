"""Opt-in actual migrated PostgreSQL integration; no ORM-created schema or media.

Root must supply TEST_DATABASE_URL for its disposable migrated database. Rows use
new cameras/sessions; immutable evidence is retained until root removes that DB.
"""
from concurrent.futures import ThreadPoolExecutor
import copy
from datetime import datetime, timedelta, timezone
from fractions import Fraction
import os
from pathlib import Path
import tempfile
from threading import Barrier
import unittest
from uuid import uuid4, UUID

from sqlalchemy import create_engine, select, func, text, inspect, insert, update, delete
from sqlalchemy.orm import sessionmaker
from sqlalchemy.exc import DBAPIError, IntegrityError
from study_tools.contracts import new_study
from study_tools.spool import SpoolReader, speed_summary_rows
from study_tools.tests.test_speed_timing import measurement, anchor, EPOCH
from traffic_api.live_speed import apply_speed_frame, verify_speed_retry, SpeedEvidenceConflict, validate_source_time, validate_measurement
from traffic_api.models import Site, Camera, ModelVersion, AnalysisSession, SpeedMeasurement
from traffic_api.persistence import TrackWriter
from traffic_api.study_snapshot import snapshot_events
from traffic_api.study_live_speed import compute_postgresql_speed


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), 'Explicit root-owned migrated private PostgreSQL required')
class SpeedTimingPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine(os.environ['TEST_DATABASE_URL'])
        cls.sessions = sessionmaker(bind=cls.engine, expire_on_commit=False)
        with cls.sessions() as db:
            if db.execute(text('SELECT version_num FROM alembic_version')).scalar_one() != '0a9c72de4b61':
                cls.engine.dispose()
                raise AssertionError('Actual Alembic observation-time migration required; create_all is not proof')
        schema = inspect(cls.engine)
        assert 'ck_speed_observation_timing' in {row['name'] for row in schema.get_check_constraints('speed_measurements')}
        assert {'ix_speed_camera_observed', 'ix_speed_camera_unknown_created'} <= {
            row['name'] for row in schema.get_indexes('speed_measurements')}

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        with self.sessions() as db:
            site = Site(name='Timing integration synthetic ONLY '+uuid4().hex, timezone_name='Asia/Dubai')
            model = ModelVersion(version='synthetic-timing-'+uuid4().hex, weights_ref='test://no-model',
                                 weights_sha256='a'*64, license_id='test', settings={})
            db.add_all([site, model]); db.flush()
            camera = Camera(site_id=site.id, name='No physical timing camera', media_path='timing-test-'+uuid4().hex)
            db.add(camera); db.flush()
            session = AnalysisSession(camera_id=camera.id, model_version_id=model.id,
                                      started_at=datetime(2026, 10, 1, tzinfo=timezone.utc))
            db.add(session); db.flush()
            self.camera, self.model, self.sid = camera.id, model.id, session.id
            db.commit()

    def row(self, track=1, entry=11, completion=17, *, sid=None, reverse=False):
        produced = measurement(track, Fraction(entry), Fraction(completion), camera=str(self.camera),
                               session=str(sid or self.sid), reverse=reverse)
        # The actual wire validator JSON-roundtrips producer tuples to lists. Compare
        # full JSON evidence at that same boundary, without changing immutable hashes.
        canonical = validate_measurement(produced, camera_id=self.camera, session_id=sid or self.sid)
        self.assertEqual(canonical['measurement_id'], produced['measurement_id'])
        self.assertEqual(canonical['payload_sha256'], produced['payload_sha256'])
        return canonical

    def event(self, row, mapping=None):
        clock = copy.deepcopy(row['crossings'][1]['after']['source_time'])
        if mapping is not None: clock['observation_anchor'] = copy.deepcopy(mapping)
        return {'kind': 'frame', 'camera_id': row['camera_id'], 'session_id': row['session_id'],
            'model_version_id': str(self.model), 'frame_id': row['crossings'][1]['after']['frame_id'],
            'timestamp': datetime.now(timezone.utc).isoformat(), 'objects': [],
            'source_time': validate_source_time(clock), 'speed': {'measurements': [copy.deepcopy(row)]}}

    def persist(self, event):
        with self.sessions() as db:
            apply_speed_frame(db, event); db.commit()

    def capture(self, start, end, *, camera=None):
        document = new_study('Synthetic observation query ONLY', 'No field evidence')
        document.update(data_kind='synthetic', readiness_request=None)
        document['source_selection'] = {'camera_ids': [str(camera or self.camera)], 'start': start, 'end': end}
        descriptor = snapshot_events(document, self.sessions, project_root=self.root)
        self.assertEqual(descriptor['schema_version'], 4)
        reader = SpoolReader(self.root, document, descriptor)
        return document, descriptor, reader

    def test_native_late_first_ingestion_uses_completion_ids_and_literal_group_statistics(self):
        rows = [self.row(1), self.row(2, 12, 16), self.row(3, 13, 15)]
        for row in rows: self.persist(self.event(row, anchor()))
        with self.sessions() as db:
            stored = db.scalars(select(SpeedMeasurement).where(SpeedMeasurement.session_id == self.sid)).all()
            self.assertEqual(len(stored), 3)
            self.assertTrue(all(item.created_at > item.observed_at for item in stored))
            self.assertEqual({item.payload_sha256 for item in stored}, {row['payload_sha256'] for row in rows})
        _, _, reader = self.capture('2026-11-14T08:00:00Z', '2026-11-14T08:01:00Z')
        raw = list(reader.rows('speed_measurements'))
        self.assertEqual([row['id'] for row in raw], sorted(row['measurement_id'] for row in rows))
        for actual in raw:
            original = next(row for row in rows if row['measurement_id'] == actual['id'])
            self.assertEqual(actual['payload_sha256'], original['payload_sha256'])
            self.assertEqual(actual['evidence'], original)
        summary, = list(speed_summary_rows(reader))
        self.assertEqual((summary['sample_count'], summary['mean_kmh']), (3, 11))
        self.assertAlmostEqual(summary['p85_kmh'], 15.3)
        for end, tracks, mean, p85 in [('06', [3], 18, 18), ('07', [2, 3], 13.5, 16.65)]:
            _, _, selected = self.capture('2026-11-14T08:00:00Z', '2026-11-14T08:00:'+end+'Z')
            self.assertEqual([row['id'] for row in selected.rows('speed_measurements')],
                sorted(row['measurement_id'] for row in rows if int(row['track_id'].rsplit(':',1)[1]) in tracks))
            stat, = list(speed_summary_rows(selected))
            self.assertEqual(stat['mean_kmh'], mean); self.assertAlmostEqual(stat['p85_kmh'], p85)
        _, _, at_start = self.capture('2026-11-14T08:00:07Z', '2026-11-14T08:00:08Z')
        self.assertEqual([row['id'] for row in at_start.rows('speed_measurements')], [rows[0]['measurement_id']])

    def test_unanchored_sql_null_insert_exact_retry_and_null_to_timed_conflict(self):
        row = self.row()
        event = self.event(row)
        self.persist(event)
        self.persist(copy.deepcopy(event))
        with self.sessions() as db:
            state = db.execute(text('SELECT observed_at IS NULL, observation_timing IS NULL, '
                'observation_timing_sha256 IS NULL FROM speed_measurements WHERE id=:id'), {'id': row['measurement_id']}).one()
            self.assertEqual(tuple(state), (True, True, True))  # JSONnull is not SQLNULL.
            verify_speed_retry(db, event)
        with self.assertRaises(SpeedEvidenceConflict): self.persist(self.event(row, anchor()))
        with self.sessions() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(SpeedMeasurement).where(SpeedMeasurement.session_id == self.sid)), 1)
            saved = db.get(SpeedMeasurement, row['measurement_id'])
            self.assertEqual(saved.evidence, row); self.assertIsNone(saved.observed_at)

    def test_timed_exact_retry_and_missing_or_changed_mapping_roll_back_without_enrichment(self):
        row = self.row()
        original = self.event(row, anchor())
        self.persist(original)
        self.persist(copy.deepcopy(original))
        with self.sessions() as db: verify_speed_retry(db, original)
        for change in (None, anchor(utc='2026-11-14T08:00:01.000000Z'), anchor(kind='recorded')):
            with self.subTest(mapping=change), self.assertRaises(SpeedEvidenceConflict):
                self.persist(self.event(row, change))
        with self.sessions() as db:
            saved = db.get(SpeedMeasurement, row['measurement_id'])
            self.assertEqual(saved.evidence, row)
            self.assertEqual(saved.observation_timing['observation_anchor'], anchor())
            self.assertEqual(saved.observed_at.astimezone(timezone.utc).isoformat(), '2026-11-14T08:00:07+00:00')

    def test_conflicting_same_epoch_distinct_id_rolls_back_whole_batch(self):
        first, second = self.row(1), self.row(2, 12, 16)
        with self.sessions() as db:
            with self.assertRaises(SpeedEvidenceConflict):
                apply_speed_frame(db, self.event(first, anchor()))
                db.flush()
                apply_speed_frame(db, self.event(second, anchor(utc='2026-11-14T08:00:01.000000Z')))
                db.flush()
            db.rollback()
        with self.sessions() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(SpeedMeasurement).where(SpeedMeasurement.session_id == self.sid)), 0)

    def test_concurrent_distinct_ids_first_mapping_only_one_anchor_can_commit(self):
        barrier = Barrier(2)
        rows = [self.row(1), self.row(2, 12, 16)]
        def apply(index):
            with self.sessions() as db:
                barrier.wait(timeout=5)
                try:
                    apply_speed_frame(db, self.event(rows[index], anchor(utc=
                        '2026-11-14T08:00:0'+str(index)+'.000000Z')))
                    db.commit()
                    return 'committed'
                except SpeedEvidenceConflict:
                    db.rollback(); return 'conflict'
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(apply, (0, 1)))
        self.assertCountEqual(outcomes, ['committed', 'conflict'])
        with self.sessions() as db:
            retained = db.scalars(select(SpeedMeasurement).where(SpeedMeasurement.session_id == self.sid)).all()
            self.assertEqual(len(retained), 1)
            self.assertEqual(retained[0].evidence, next(row for row in rows if row['measurement_id'] == retained[0].id))

    def test_actual_writer_concurrent_first_session_creation_cannot_accept_two_conflicting_mappings(self):
        sid = uuid4()  # No AnalysisSession exists before either actual writer applies.
        rows = [self.row(1, sid=sid), self.row(2, 12, 16, sid=sid)]
        barrier = Barrier(2)
        def apply(index):
            writer = TrackWriter('unused-no-connection', self.root/('unused-'+str(index)+'.sqlite'), session_factory=self.sessions)
            with self.sessions() as db:
                barrier.wait(timeout=5)
                try:
                    writer._apply(db, self.event(rows[index], anchor(utc='2026-11-14T08:00:0'+str(index)+'.000000Z')))
                    db.commit(); return 'committed'
                except (SpeedEvidenceConflict, IntegrityError):
                    db.rollback(); return 'rejected'
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(apply, (0, 1)))
        self.assertCountEqual(outcomes, ['committed', 'rejected'])
        with self.sessions() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(AnalysisSession).where(AnalysisSession.id == sid)), 1)
            self.assertEqual(db.scalar(select(func.count()).select_from(SpeedMeasurement).where(SpeedMeasurement.session_id == sid)), 1)

    def test_migrated_constraints_reject_partial_missing_json_fields_and_keep_evidence_immutable(self):
        own = self.row()
        self.persist(self.event(own))
        for operation in (update(SpeedMeasurement).where(SpeedMeasurement.id == own['measurement_id']).values(speed_kmh=99),
                          delete(SpeedMeasurement).where(SpeedMeasurement.id == own['measurement_id'])):
            with self.sessions() as db, self.assertRaises(DBAPIError):
                db.execute(operation); db.flush()
        for index, projection in enumerate(({'observed_at': datetime.now(timezone.utc)},
            {'observed_at': datetime.now(timezone.utc), 'observation_timing': {}, 'observation_timing_sha256': 'a'*64},
            {'observed_at': datetime.now(timezone.utc), 'observation_timing': {'schema_version': 1}, 'observation_timing_sha256': 'a'*64})):
            row = self.row(100+index)
            values = {'id': row['measurement_id'], 'camera_id': self.camera, 'session_id': self.sid,
                'source_track_id': 100+index, 'source_epoch': row['source_epoch'], 'calibration_id': row['calibration_id'],
                'calculation_sha256': row['calibration']['calculation_sha256'], 'direction': row['direction'],
                'observed_label': row['label'], 'speed_kmh': row['speed_kmh'], 'elapsed_seconds': row['elapsed_seconds'],
                'payload_sha256': row['payload_sha256'], 'evidence': row, **projection}
            with self.subTest(projection=projection), self.sessions() as db, self.assertRaises(DBAPIError):
                db.execute(insert(SpeedMeasurement), values); db.flush()

    def test_unknown_diagnostic_all_sessions_and_closed_known_session_metadata_are_explicit(self):
        known = self.row()
        self.persist(self.event(known, anchor()))
        with self.sessions() as db:
            other = AnalysisSession(camera_id=self.camera, model_version_id=self.model,
                started_at=datetime(2020, 1, 1, tzinfo=timezone.utc))
            db.add(other); db.flush(); other_sid = other.id
            db.commit()
        outside = self.row(12, sid=other_sid)
        self.persist(self.event(outside))
        with self.sessions() as db:
            diagnostic_start = db.execute(text('SELECT CURRENT_TIMESTAMP')).scalar_one()
        unknown = [self.row(10), self.row(11, sid=other_sid)]
        for row in unknown: self.persist(self.event(row))
        with self.sessions() as db:
            owner = db.get(AnalysisSession, self.sid)
            owner.ended_at = datetime(2026, 10, 2, tzinfo=timezone.utc)
            selected_camera = db.get(Camera, self.camera)
            other_camera = Camera(site_id=selected_camera.site_id, name='Unselected timing control', media_path='timing-other-'+uuid4().hex)
            db.add(other_camera); db.flush()
            other_session = AnalysisSession(camera_id=other_camera.id, model_version_id=self.model,
                started_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
            db.add(other_session); db.flush()
            excluded_camera, excluded_session = other_camera.id, other_session.id
            db.commit()
        excluded = measurement(99, camera=str(excluded_camera), session=str(excluded_session))
        self.persist(self.event(excluded))
        document, descriptor, reader = self.capture(diagnostic_start.isoformat(), (diagnostic_start+timedelta(minutes=1)).isoformat())
        self.assertEqual(list(reader.rows('speed_measurements')), [])
        diagnostics = list(reader.rows('speed_timing_diagnostics'))
        self.assertEqual([row['id'] for row in diagnostics], sorted(row['measurement_id'] for row in unknown))
        for actual in diagnostics:
            expected = next(row for row in unknown if row['measurement_id'] == actual['id'])
            self.assertEqual(actual['payload_sha256'], expected['payload_sha256']); self.assertEqual(actual['evidence'], expected)
        status = compute_postgresql_speed(document, descriptor, self.root)
        self.assertEqual((status['sample_count'], status['diagnostic_unknown_count']), (0, 2))
        self.assertTrue(status['diagnostic_scope']['not_observation_denominator'])
        self.assertEqual(status['diagnostic_scope']['session_scope'], 'all_retained_sessions')
        _, _, old = self.capture('2026-11-14T08:00:00Z', '2026-11-14T08:01:00Z')
        self.assertEqual([row['id'] for row in old.rows('speed_measurements')], [known['measurement_id']])
        self.assertIn(str(self.sid), {row['id'] for row in old.rows('sessions')})


if __name__ == '__main__':
    unittest.main()
