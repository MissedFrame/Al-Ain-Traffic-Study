"""Review cursors use scoped, serializable IDs after the ORM session closes."""

from datetime import datetime, timezone
import unittest
from unittest.mock import Mock
from uuid import UUID

from sqlalchemy import JSON, Column, MetaData, Table, create_engine, event
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import sessionmaker

from traffic_api.live_run_controller import LiveRunController
from traffic_api.models import OperatorReview, PassageEvent, TurningEvent, VehicleTrack
from traffic_api.prototype_run_controller import PrototypeRunController


class ReviewQueuePaginationTests(unittest.TestCase):
    def setUp(self):
        self.run_id = str(UUID(int=100))
        self.camera, self.session, self.model = (UUID(int=value) for value in (101, 102, 103))
        self.track_ids = tuple(UUID(int=value) for value in (1, 3, 5, 7, 9))
        schema = MetaData()

        # Keep mapped columns and their result types with a local database. PostgreSQL
        # constraint DDL and JSONB storage are outside this session-lifetime test.
        def table(model, names=None):
            source = model.__table__
            return Table(source.name, schema, *(
                Column(column.name, JSON() if isinstance(column.type, JSONB) else column.type,
                       primary_key=column.primary_key)
                for column in source.columns if names is None or column.name in names
            ))

        tracks = table(VehicleTrack)
        table(OperatorReview)
        for model in (PassageEvent, TurningEvent):
            table(model, {'id', 'track_id', 'camera_id', 'session_id'})

        engine = create_engine('sqlite://')
        self.engine = engine
        self.addCleanup(engine.dispose)
        self.sessions = sessionmaker(engine, expire_on_commit=True)

        def track(track_id, camera, session):
            return dict(id=track_id, camera_id=camera, session_id=session, model_version_id=self.model,
                        source_track_id=track_id.int, vehicle_class_code='UNKNOWN', observed_label='car',
                        started_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
                        observation_count=1, missed_frame_count=0)

        records = [track(track_id, self.camera, self.session) for track_id in reversed(self.track_ids)]
        records += [track(UUID(int=2), self.camera, UUID(int=104)),
                    track(UUID(int=4), UUID(int=105), self.session)]
        with engine.begin() as connection:
            schema.create_all(connection)
            connection.execute(tracks.insert(), records)

    def _file_queue(self):
        controller = object.__new__(PrototypeRunController)
        controller._sessions = self.sessions
        controller.get_run = lambda run_id: {'camera_id': str(self.camera), 'session_id': str(self.session)}
        controller._read_target_evidence_index = Mock(return_value={
            'camera_id': str(self.camera), 'session_id': str(self.session), 'candidates': {},
        })
        return controller.tracks

    def _closed_live_queue(self):
        controller = object.__new__(LiveRunController)
        controller._sessions = self.sessions
        controller._closed_data = lambda run_id: {
            'manifest': {'camera_id': str(self.camera), 'session_id': str(self.session)},
            'index': {'candidates': {}, 'capped': False},
        }
        return controller.closed_tracks

    def _assert_page(self, page, expected, next_cursor=None):
        self.assertEqual(page['run_id'], self.run_id)
        self.assertEqual(page['session_id'], str(self.session))
        self.assertEqual(page['next_cursor'], None if next_cursor is None else str(next_cursor))
        self.assertEqual([row['target']['track_id'] for row in page['items']], list(map(str, expected)))
        for row in page['items']:
            self.assertEqual(row['target']['camera_id'], str(self.camera))
            self.assertEqual(row['target']['session_id'], str(self.session))

    def _assert_pagination(self, queue):
        first, second, third, fourth, last = self.track_ids
        with self.subTest(boundary='exact limit'):
            self._assert_page(queue(self.run_id, limit=5), self.track_ids)
        with self.subTest(boundary='one lookahead row'):
            self._assert_page(queue(self.run_id, limit=4), (first, second, third, fourth), fourth)
        with self.subTest(boundary='cursor chain and last page'):
            page = queue(self.run_id, limit=2)
            self._assert_page(page, (first, second), second)
            page = queue(self.run_id, limit=2, cursor=page['next_cursor'])
            self._assert_page(page, (third, fourth), fourth)
            page = queue(self.run_id, limit=2, cursor=page['next_cursor'])
            self._assert_page(page, (last,))
            self._assert_page(queue(self.run_id, limit=2, cursor=str(last)), ())

    def test_file_queue_uses_last_returned_track_after_rollback(self):
        self._assert_pagination(self._file_queue())

    def test_live_review_has_constant_query_count(self):
        queue = self._closed_live_queue()
        statements = []

        def count(connection, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        event.listen(self.engine, 'before_cursor_execute', count)
        self.addCleanup(event.remove, self.engine, 'before_cursor_execute', count)
        for size in (1, 4, 25, 100):
            with self.subTest(limit=size):
                statements.clear()
                page = queue(self.run_id, limit=size)
                self.assertEqual(len(page['items']), min(size, len(self.track_ids)))
                self.assertEqual(len(statements), 4)

    def test_file_queue_reads_heads_counts_and_evidence_once_for_the_page(self):
        queue = self._file_queue()
        statements = []

        def before_execute(connection, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        event.listen(self.engine, 'before_cursor_execute', before_execute)
        self.addCleanup(event.remove, self.engine, 'before_cursor_execute', before_execute)
        page = queue(self.run_id, limit=4)

        self._assert_page(page, self.track_ids[:4], self.track_ids[3])
        self.assertEqual(len(statements), 4)
        queue.__self__._read_target_evidence_index.assert_called_once_with(self.run_id)
        for item in page['items']:
            self.assertEqual(item['head_revision'], 0)
            self.assertEqual(item['persisted_passages'], 0)
            self.assertEqual(item['persisted_turns'], 0)
            self.assertEqual(item['target']['evidence_unavailable_reason'], 'no_confirmed_frame')

    def test_closed_live_queue_uses_last_returned_track_after_rollback(self):
        self._assert_pagination(self._closed_live_queue())
