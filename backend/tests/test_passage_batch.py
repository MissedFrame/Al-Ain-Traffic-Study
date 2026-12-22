"""Check the writer's SQL, rollback and closure in a disposable schema."""
from datetime import timedelta
import json
import os
from pathlib import Path
import runpy
import sqlite3
import unittest
from unittest.mock import patch
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import event, func, inspect, select, text

import test_passage_store as fixtures
from test_passage_engine import T0, box, config
from traffic_api import passage_store
from traffic_api.models import (AnalysisSession, CountingLine, PassageCoverageBucket,
                                PassageEvent, PassageTrackState, VehicleTrack)
from traffic_api.passage_engine import config_sha256
from traffic_api.persistence import TrackWriter


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), 'requires an isolated PostgreSQL TEST_DATABASE_URL')
class PassageBatchTests(unittest.TestCase):
    def setUp(self):
        fixtures.PassageStoreTests.setUp(self)
        self.addCleanup(fixtures.PassageStoreTests.tearDown, self)
        self.writer = TrackWriter('isolated', Path('unused'), session_factory=self.sessions)
        self.local = sqlite3.connect(':memory:')
        self.addCleanup(self.local.close)
        self.local.execute('CREATE TABLE track_outbox (id INTEGER PRIMARY KEY, payload TEXT, created_at TEXT)')

    def frame(self, n, *, sid=None, source=1, confirmed_at=3, ended=(), seconds=None):
        timestamp = T0 + timedelta(seconds=(n - 1) * .05 if seconds is None else seconds)
        return dict(kind='frame', session_id=str(sid or self.sid), camera_id=str(self.camera),
                    model_version_id=str(self.model), frame_id=n, timestamp=timestamp.isoformat(),
                    counting_context=self.context,
                    tracking={'algorithm': 'motion_v2', 'ended_ids': list(ended)},
                    objects=[dict(track_id=source, label='car', confidence=.9,
                                  box=box(.3 if n % 4 in (1, 2) else .7), confirmed=n >= confirmed_at,
                                  first_frame_id=1, first_seen_at=T0.isoformat(), track_hits=n)])

    def enqueue(self, frames):
        self.local.executemany('INSERT INTO track_outbox(payload,created_at) VALUES (?,?)',
                               [(json.dumps(row), T0.isoformat()) for row in frames])
        self.local.commit()

    def replay(self, frames):
        self.enqueue(frames)
        self.assertEqual(self.writer._replay(self.local)['processed'], len(frames))

    def test_one_checkpoint_and_coverage_write_for_repeats_across_midnight(self):
        statements = []
        def collect(connection, cursor, sql, parameters, context, many):
            statements.append(' '.join(sql.lower().split()))
        event.listen(self.engine, 'before_cursor_execute', collect)
        frames = [self.frame(n, confirmed_at=6) for n in range(1, 9)]
        try:
            self.replay(frames)
        finally:
            event.remove(self.engine, 'before_cursor_execute', collect)
        for pattern in ('insert into passage_coverage_buckets', 'insert into passage_track_states',
                        'from passage_track_states', 'from passage_sessions'):
            self.assertEqual(sum(pattern in sql for sql in statements), 1, pattern)
        self.assertFalse(any('from vehicle_tracks' in sql for sql in statements))
        self.replay(frames)  # crash between the PostgreSQL commit and SQLite acknowledgment
        with self.sessions() as db:
            buckets = db.scalars(select(PassageCoverageBucket).order_by(PassageCoverageBucket.bucket_start)).all()
            self.assertEqual([r.frame_count for r in buckets], [2, 6])
            self.assertEqual(buckets[0].first_frame_at, T0)
            self.assertEqual(buckets[1].last_frame_at, T0 + timedelta(seconds=.35))
            self.assertEqual(db.scalar(select(PassageTrackState)).state['last_frame'], 8)
            rows = db.scalars(select(PassageEvent).order_by(PassageEvent.crossing_index)).all()
            self.assertEqual([(r.crossing_index,r.frame_after) for r in rows], [(1,3), (2,5), (3,7)])
            self.assertEqual([r.crossed_at for r in rows],
                             [T0 + timedelta(seconds=s) for s in (.075, .175, .275)])

    def test_same_batch_close_drops_only_its_state_and_keeps_coverage(self):
        other = uuid4()
        first = [self.frame(n) for n in range(1, 5)]
        second = [self.frame(n, sid=other) for n in range(1, 5)]
        close = dict(kind='end', session_id=str(self.sid), reason='stopped')
        self.replay(first[:2] + second + first[2:] + [close, self.frame(5)])
        with self.sessions() as db:
            self.assertEqual(db.scalars(select(PassageTrackState.session_id)).all(), [other])
            self.assertEqual(db.scalar(select(func.sum(PassageCoverageBucket.frame_count))), 8)
            self.assertCountEqual(db.scalars(select(PassageEvent.session_id)).all(), [self.sid, other])
            self.assertEqual(db.get(AnalysisSession, self.sid).last_frame_id, 4)
        last = self.frame(5, sid=other, ended=[1])
        last['objects'] = []
        self.replay([self.frame(4, sid=other), last])
        with self.sessions() as db:
            self.assertIsNone(db.scalar(select(PassageTrackState)))
            self.assertEqual(db.scalar(select(func.sum(PassageCoverageBucket.frame_count))), 9)

    def test_end_in_same_frame_cannot_confirm_a_crossing_for_a_closed_track(self):
        self.enqueue([self.frame(n) for n in range(1, 4)] + [self.frame(4, ended=[1])])
        with self.assertRaisesRegex(ValueError, 'committed vehicle track'):
            self.writer._replay(self.local)
        self.assertEqual(self.local.execute('SELECT count(*) FROM track_outbox').fetchone()[0], 4)
        with self.sessions() as db:
            self.assertIsNone(db.get(AnalysisSession, self.sid))

    def test_zero_source_cannot_skip_constraints_via_immediate_close(self):
        self.enqueue([self.frame(1, source=0), dict(kind='end', session_id=str(self.sid), reason='stopped')])
        with self.assertRaisesRegex(ValueError, 'positive'):
            self.writer._replay(self.local)

    def test_failure_during_flush_leaves_no_state_and_retries_once(self):
        self.enqueue([self.frame(n) for n in range(1, 5)])
        def fail_flush(connection, cursor, sql, parameters, context, many):
            if sql.startswith('INSERT INTO passage_coverage_buckets'):
                raise RuntimeError('injected lost connection')
        event.listen(self.engine, 'before_cursor_execute', fail_flush)
        try:
            with self.assertRaisesRegex(RuntimeError, 'injected lost connection'):
                self.writer._replay(self.local)
        finally:
            event.remove(self.engine, 'before_cursor_execute', fail_flush)
        with self.sessions() as db:
            for model in (VehicleTrack, PassageEvent, PassageTrackState, PassageCoverageBucket, AnalysisSession):
                self.assertIsNone(db.scalar(select(model)))
        self.assertEqual(self.writer._replay(self.local)['processed'], 4)
        with self.sessions() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(PassageEvent)), 1)
            self.assertEqual(db.scalar(select(func.sum(PassageCoverageBucket.frame_count))), 4)

    def test_multiple_lines_checkpoint_limit_and_clock_reversal(self):
        with self.sessions() as db:
            cfg = config(timezone_name='UTC')
            db.add(CountingLine(camera_id=self.camera, name='Second', version=1, enabled=True,
                                config=cfg, config_sha256=config_sha256(cfg)))
            db.commit()
            self.context = passage_store.capture_context(db, self.camera)
        with patch.object(passage_store, '_CHECKPOINT_ROWS', 2):
            self.replay([self.frame(n) for n in range(1, 7)])
        self.replay([self.frame(7, seconds=.22), self.frame(8, seconds=.12)])
        with self.sessions() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(PassageEvent)), 4)
            self.assertEqual(db.scalar(select(func.sum(PassageCoverageBucket.frame_count))), 16)
            self.assertEqual(db.scalar(select(func.max(PassageCoverageBucket.last_frame_at))),
                             T0 + timedelta(seconds=.25))
            self.assertEqual([s['last_frame'] for s in db.scalars(select(PassageTrackState.state))], [8, 8])

    def test_index_round_trip_preserves_track_rows_and_session_lookup(self):
        self.replay([self.frame(n) for n in range(1, 5)])
        migration = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                                      'migrations/versions/2c1e94f06d83_active_track_indexes.py'))
        def indexes(c):
            return {i['name']: i for i in inspect(c).get_indexes('vehicle_tracks')}
        with self.engine.begin() as c:
            original = c.execute(select(VehicleTrack)).all()
            self.assertEqual(len(original), 1)
            with Operations.context(MigrationContext.configure(c)):
                migration['downgrade']()
                self.assertIn('ix_track_session_last_seen', indexes(c))
                migration['upgrade']()
            after = indexes(c)
            self.assertNotIn('ix_track_session_last_seen', after)
            self.assertEqual(after['ix_track_session']['column_names'], ['session_id'])
            partial = after['ix_track_open_session_source']
            self.assertEqual(partial['column_names'], ['session_id', 'source_track_id'])
            self.assertIn('ended_at IS NULL', partial['dialect_options']['postgresql_where'])
            self.assertTrue(c.scalar(text("SELECT bool_and(indisvalid) FROM pg_index "
                                          "WHERE indrelid = 'vehicle_tracks'::regclass")))
            self.assertEqual(c.execute(select(VehicleTrack)).all(), original)
