from __future__ import annotations

import os
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from sqlalchemy import select

from traffic_api.models import Camera, ModelVersion, Site, VehicleClass, VehicleTrack, AnalysisSession
from traffic_api.persistence import LABEL_CODES, TrackWriter
from postgres_test_helper import isolated_postgres_schema


class TrackPersistenceOutboxTests(unittest.TestCase):
    def test_database_outage_leaves_only_metadata_in_sqlite_and_is_reported(self):
        def unavailable_database():
            raise OSError("isolated test database unavailable")

        with tempfile.TemporaryDirectory() as temp:
            outbox_path = Path(temp) / "outbox.sqlite"
            writer = TrackWriter("unused", outbox_path, session_factory=unavailable_database)
            writer.open()
            camera_id, model_id, session_id = uuid4(), uuid4(), uuid4()
            writer.prepare_capture(camera_id, model_id)
            self.assertTrue(writer.submit_frame(
                camera_id, session_id, 1, datetime.now(timezone.utc),
                [{"track_id": 7, "label": "person", "confidence": .9, "box": [0, 0, 1, 1]}],
            ))
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and writer.snapshot()["status"] != "error":
                time.sleep(.02)
            state = writer.snapshot()
            try:
                self.assertEqual(state["status"], "error")
                self.assertGreaterEqual(state["pending"], 1)
                self.assertGreater(state["outbox_pending_bytes"], 0)
                self.assertIsNotNone(state["oldest_pending_age_seconds"])
                self.assertGreater(state["outbox_disk_bytes"], 0)
                with closing(sqlite3.connect(outbox_path)) as connection:
                    payload = connection.execute("SELECT payload FROM track_outbox").fetchone()[0]
                    actual_payload_bytes = connection.execute(
                        "SELECT SUM(length(CAST(payload AS BLOB))) FROM track_outbox"
                    ).fetchone()[0]
                self.assertIn('"label":"person"', payload)
                self.assertEqual(state["outbox_pending_bytes"], actual_payload_bytes)
                self.assertNotIn("image_jpeg_base64", payload)
                self.assertNotIn("data:image", payload)
            finally:
                writer.close(timeout=2)

    def test_outbox_capacity_uses_utf8_payload_bytes_and_reserves_session_close(self):
        frame_event = {"kind": "frame", "session_id": str(uuid4()), "payload": "é" * 400}
        end_event = {"kind": "end", "session_id": frame_event["session_id"], "reason": "stopped"}
        frame_size = len(json.dumps(frame_event, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        end_size = len(json.dumps(end_event, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        max_bytes = frame_size + end_size + frame_size // 4 + 4
        reserve = min(64 * 1024, max_bytes // 10)
        self.assertLessEqual(frame_size, max_bytes - reserve)
        self.assertGreater(frame_size * 2, max_bytes - reserve)
        self.assertLessEqual(frame_size + end_size, max_bytes)

        with tempfile.TemporaryDirectory() as temp:
            outbox_path = Path(temp) / "outbox.sqlite"
            writer = TrackWriter("unused", outbox_path, outbox_max_bytes=max_bytes)
            with closing(sqlite3.connect(outbox_path)) as connection:
                connection.execute(
                    "CREATE TABLE track_outbox (id INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT NOT NULL, created_at TEXT NOT NULL)"
                )
                writer._store_outbox(connection, frame_event)
                with self.assertRaisesRegex(RuntimeError, "payload-byte limit"):
                    writer._store_outbox(connection, {**frame_event, "frame_id": 2})
                writer._store_outbox(connection, end_event)
                state = writer.snapshot()
                count, actual_bytes = connection.execute(
                    "SELECT COUNT(*), SUM(length(CAST(payload AS BLOB))) FROM track_outbox"
                ).fetchone()
                self.assertEqual(count, 2)
                self.assertEqual(state["outbox_pending_bytes"], actual_bytes)
                self.assertLessEqual(actual_bytes, max_bytes)
                self.assertIsNotNone(state["oldest_pending_age_seconds"])
                self.assertGreater(state["outbox_disk_bytes"], 0)

    def test_open_drops_redundant_rowid_index(self):
        def unavailable_database():
            raise OSError("isolated test database unavailable")

        with tempfile.TemporaryDirectory() as temp:
            outbox_path = Path(temp) / "outbox.sqlite"
            with closing(sqlite3.connect(outbox_path)) as connection:
                connection.execute(
                    "CREATE TABLE track_outbox (id INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT NOT NULL, created_at TEXT NOT NULL)"
                )
                connection.execute("CREATE INDEX ix_track_outbox_id ON track_outbox(id)")
            writer = TrackWriter("unused", outbox_path, session_factory=unavailable_database)
            writer.open()
            try:
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and writer.snapshot()["status"] != "error":
                    time.sleep(.01)
                with closing(sqlite3.connect(outbox_path)) as connection:
                    indexes = connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='index' AND name='ix_track_outbox_id'"
                    ).fetchall()
                self.assertEqual(indexes, [])
            finally:
                writer.close(timeout=2)

    def test_pending_snapshot_has_no_gap_while_ingress_moves_to_outbox(self):
        def unavailable_database():
            raise OSError("isolated test database unavailable")

        with tempfile.TemporaryDirectory() as temp:
            writer = TrackWriter("unused", Path(temp) / "outbox.sqlite", session_factory=unavailable_database)
            store_entered = threading.Event()
            allow_store = threading.Event()
            store = writer._store_outbox

            def gated_store(outbox, event):
                if event.get("kind") == "frame":
                    store_entered.set()
                    if not allow_store.wait(3):
                        raise TimeoutError("test store gate timed out")
                return store(outbox, event)

            writer._store_outbox = gated_store
            writer.open()
            camera_id, model_id, session_id = uuid4(), uuid4(), uuid4()
            writer.prepare_capture(camera_id, model_id)
            try:
                self.assertTrue(writer.submit_frame(
                    camera_id, session_id, 1, datetime.now(timezone.utc),
                    [{"track_id": 1, "label": "car", "confidence": .9, "box": [.1, .2, .3, .4]}],
                ))
                self.assertTrue(store_entered.wait(2))
                # Queue.get() has removed the frame, but the durable outbox
                # commit has not happened yet. It must still count as pending.
                self.assertEqual(writer.snapshot()["pending"], 1)
                allow_store.set()
                deadline = time.monotonic() + 3
                # Local commit and the failed PostgreSQL replay are separate
                # events. Between them the correct state is still pending.
                # Check the no-gap invariant at every observation, including
                # that interval, and require both outcomes by the same deadline.
                while True:
                    state = writer.snapshot()
                    self.assertEqual(state["pending"], 1)
                    if state["outbox_pending_bytes"] and state["status"] == "error":
                        break
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(.01)
                self.assertGreater(state["outbox_pending_bytes"], 0)
                self.assertEqual(state["status"], "error")
            finally:
                allow_store.set()
                writer.close(timeout=2)


class TrackMotionRevisionOutboxTests(unittest.TestCase):
    def test_motion_revisions_round_trip_outbox_without_losing_confirmation_metadata(self):
        camera_id, model_id, sid = uuid4(), uuid4(), uuid4()
        timestamp = datetime(2026, 11, 6, 12, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            writer = TrackWriter('unused', Path(directory) / 'unused.sqlite')
            writer.prepare_capture(camera_id, model_id)
            with closing(sqlite3.connect(':memory:')) as outbox:
                outbox.execute('CREATE TABLE track_outbox ('
                               'id INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT NOT NULL, created_at TEXT NOT NULL)')
                for algorithm in ('motion_v1', 'motion_v2'):
                    with self.subTest(algorithm=algorithm):
                        tracking = {'algorithm':algorithm, 'min_hits':3, 'max_lost_seconds':1.5,
                                    'ended_ids':[f'{sid}:2']}
                        obj = {'track_id':f'{sid}:1', 'label':'car', 'confidence':0.9,
                               'box':[0.1, 0.2, 0.3, 0.4], 'confirmed':True, 'track_hits':3,
                               'first_frame_id':1, 'first_seen_at':timestamp.isoformat()}
                        self.assertTrue(writer.submit_frame(camera_id, sid, 3, timestamp, [obj], tracking=tracking))
                        event = writer._queue.get_nowait()
                        writer._store_outbox(outbox, event)
                        writer._queue.task_done()
                        saved = json.loads(outbox.execute(
                            'SELECT payload FROM track_outbox ORDER BY id DESC LIMIT 1').fetchone()[0])
                        self.assertEqual(saved, event)
                        self.assertEqual(saved['tracking'], {**tracking, 'ended_ids':[2]})
                        self.assertEqual(saved['objects'][0], {**obj, 'track_id':1})
                        self.assertEqual(saved['session_id'], str(sid))
                        self.assertEqual(saved['model_version_id'], str(model_id))
                        self.assertNotIn('image_jpeg_base64', saved)

    def test_motion_revisions_reject_invalid_confirmation_and_foreign_end_ids(self):
        camera_id, model_id, sid = uuid4(), uuid4(), uuid4()
        timestamp = datetime(2026, 11, 6, 12, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            writer = TrackWriter('unused', Path(directory) / 'unused.sqlite')
            writer.prepare_capture(camera_id, model_id)
            obj = {'track_id':f'{sid}:1', 'label':'car', 'confidence':0.9,
                   'box':[0.1, 0.2, 0.3, 0.4], 'confirmed':True, 'track_hits':3,
                   'first_frame_id':1, 'first_seen_at':timestamp.isoformat()}
            for algorithm in ('motion_v1', 'motion_v2'):
                tracking = {'algorithm':algorithm, 'min_hits':3, 'max_lost_seconds':1.5, 'ended_ids':[]}
                for changes in ({'confirmed':'true'}, {'track_hits':True}, {'first_frame_id':-1},
                                {'first_seen_at':'invalid'}):
                    with self.subTest(algorithm=algorithm, changes=changes):
                        self.assertFalse(writer.submit_frame(
                            camera_id, sid, 3, timestamp, [{**obj, **changes}], tracking=tracking))
                self.assertFalse(writer.submit_frame(
                    camera_id, sid, 3, timestamp, [obj],
                    tracking={**tracking, 'ended_ids':[f'{uuid4()}:2']}))
            for algorithm in ('motion_v3', None, [], {}):
                with self.subTest(unsupported_algorithm=algorithm):
                    self.assertFalse(writer.submit_frame(
                        camera_id, sid, 3, timestamp, [obj],
                        tracking={'algorithm':algorithm, 'min_hits':3, 'max_lost_seconds':1.5, 'ended_ids':[]}))
            self.assertTrue(writer._queue.empty())


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "requires explicit isolated PostgreSQL TEST_DATABASE_URL")
class TrackPersistencePostgresTests(unittest.TestCase):
    def setUp(self):
        self.schema_context = isolated_postgres_schema()
        self.schema, self.engine, self.session_factory = self.schema_context.__enter__()
        with self.session_factory() as session:
            site = Site(name="Persistence test", timezone_name="Asia/Dubai")
            model = ModelVersion(
                version=f"test-{uuid4()}", weights_ref="local-test-model", license_id="test",
                settings={},
            )
            session.add_all([site, model])
            session.flush()
            camera = Camera(site_id=site.id, name="Test camera", media_path="test-camera")
            session.add(camera)
            for code, label in ((code, code.title()) for code in LABEL_CODES.values()):
                session.add(VehicleClass(code=code, label=label))
            session.commit()
            self.camera_id, self.model_id = camera.id, model.id

    def tearDown(self):
        self.schema_context.__exit__(None, None, None)

    def test_all_six_labels_persist_and_absent_tracks_close_at_last_seen(self):
        with tempfile.TemporaryDirectory() as temp:
            with self._writer(Path(temp) / "outbox.sqlite", self.session_factory) as writer:
                writer.prepare_capture(self.camera_id, self.model_id)
                session_id = uuid4()
                start = datetime(2026, 11, 6, 12, tzinfo=timezone.utc)
                objects = [
                    {"track_id": f"{session_id}:{index + 1}", "label": label, "confidence": 0.9, "box": [0.1, 0.2, 0.3, 0.4]}
                    for index, label in enumerate(LABEL_CODES)
                ]
                self.assertTrue(writer.submit_frame(self.camera_id, session_id, 1, start, objects))
                self._wait_drained(writer)
                for frame_id in range(2, 13):
                    self.assertTrue(writer.submit_frame(self.camera_id, session_id, frame_id, start + timedelta(seconds=frame_id / 30), []))
                    self._wait_drained(writer)
                writer.end_session(session_id, "stopped")
                self._wait_drained(writer)
                with self.session_factory() as session:
                    tracks = session.scalars(select(VehicleTrack).order_by(VehicleTrack.source_track_id)).all()
                    self.assertEqual([track.observed_label for track in tracks], list(LABEL_CODES))
                    self.assertEqual({track.vehicle_class_code for track in tracks}, set(LABEL_CODES.values()))
                    self.assertTrue(all(track.ended_at == track.last_seen_at for track in tracks))
                    self.assertTrue(all(track.end_reason == "not_seen" for track in tracks))
                    self.assertTrue(all(track.observation_count == 1 for track in tracks))
                    analysis = session.get(AnalysisSession, session_id)
                    self.assertEqual(analysis.end_reason, "stopped")

    def test_postgres_commit_replay_is_idempotent(self):
        with tempfile.TemporaryDirectory() as temp:
            writer = TrackWriter("unused", Path(temp) / "outbox.sqlite", session_factory=self.session_factory)
            writer.prepare_capture(self.camera_id, self.model_id)
            session_id = uuid4()
            event = {
                "kind": "frame", "camera_id": str(self.camera_id), "model_version_id": str(self.model_id),
                "session_id": str(session_id), "frame_id": 22,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "objects": [{"track_id": 8, "label": "car", "confidence": 0.8, "box": [0.1, 0.2, 0.3, 0.4]}],
            }
            with self.session_factory() as session:
                writer._apply(session, event)
                session.commit()
            with self.session_factory() as session:
                writer._apply(session, event)  # simulates crash after PG commit, before SQLite delete
                session.commit()
            with self.session_factory() as session:
                track = session.scalar(select(VehicleTrack).where(VehicleTrack.session_id == session_id))
                self.assertEqual(track.observation_count, 1)
                self.assertEqual(track.last_frame_id, 22)

    def test_300_track_multirow_upsert_preserves_frame_and_motion_semantics(self):
        with tempfile.TemporaryDirectory() as temp:
            with self._writer(Path(temp) / "outbox.sqlite", self.session_factory) as writer:
                writer.prepare_capture(self.camera_id, self.model_id)
                sid = uuid4()
                start = datetime(2026, 11, 6, 12, tzinfo=timezone.utc)
                tracking = {"algorithm": "motion_v1", "ended_ids": [], "max_lost_seconds": 1.5, "min_hits": 3}

                def object_row(track_id, hits, confirmed, confidence=0.9):
                    return {
                        "track_id": f"{sid}:{track_id}",
                        "label": list(LABEL_CODES)[track_id % len(LABEL_CODES)],
                        "confidence": confidence,
                        "box": [0.1, 0.2, 0.3, 0.4],
                        "confirmed": confirmed,
                        "track_hits": hits,
                        "first_frame_id": 1,
                        "first_seen_at": start.isoformat(),
                    }

                def send(frame_id, objects, ended_ids=()):
                    meta = {
                        **tracking,
                        "ended_ids": [f"{sid}:{track_id}" for track_id in ended_ids],
                    }
                    self.assertTrue(writer.submit_frame(
                        self.camera_id, sid, frame_id,
                        start + timedelta(seconds=frame_id / 30), objects, tracking=meta,
                    ))
                    self._wait_drained(writer)

                # Tentative observations advance frame watermark but create no rows.
                send(1, [object_row(index, 1, False) for index in range(300)])
                with self.session_factory() as session:
                    self.assertEqual(session.scalars(
                        select(VehicleTrack).where(VehicleTrack.session_id == sid)
                    ).all(), [])

                # All 300 are confirmed. A duplicate track ID in the same frame
                # resolves to the final observation in that frame and is one SQL upsert.
                frame_two = [object_row(index, 2, True) for index in range(300)]
                frame_two.append(object_row(0, 2, True, confidence=0.99))
                send(2, frame_two)
                send(3, [object_row(index, 3, True) for index in range(1, 300)], ended_ids=[299])
                # A closed ID must not be reopened by a later frame in this session.
                send(4, [object_row(index, 4, True) for index in range(1, 300)])

                with self.session_factory() as session:
                    rows = session.scalars(
                        select(VehicleTrack).where(VehicleTrack.session_id == sid)
                    ).all()
                    self.assertEqual(len(rows), 300)
                    self.assertTrue(all(row.observation_count == 4 for row in rows if row.source_track_id not in {0, 299}))
                    track_299 = next(row for row in rows if row.source_track_id == 299)
                    self.assertEqual(track_299.observation_count, 3)
                    self.assertEqual(track_299.last_frame_id, 3)
                    self.assertEqual(track_299.end_reason, "tracker_lost")
                    track_0 = next(row for row in rows if row.source_track_id == 0)
                    self.assertEqual(track_0.confidence, 0.99)
                    self.assertEqual(track_0.last_frame_id, 2)
                    self.assertEqual(track_0.observation_count, 2)
                    analysis = session.get(AnalysisSession, sid)
                    self.assertEqual(analysis.last_frame_id, 4)

                self.assertTrue(writer.end_session(sid, "stopped"))
                self._wait_drained(writer)

    def test_outbox_survives_writer_restart_and_replays_when_postgres_returns(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "outbox.sqlite"

            def unavailable_database():
                raise OSError("temporary integration outage")

            with self._writer(path, unavailable_database) as first:
                first.prepare_capture(self.camera_id, self.model_id)
                sid = uuid4()
                self.assertTrue(first.submit_frame(
                    self.camera_id, sid, 4, datetime.now(timezone.utc),
                    [{"track_id": f"{sid}:902", "label": "truck", "confidence": .88, "box": [.1, .1, .9, .9]}],
                ))
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline and first.snapshot()["status"] != "error":
                    time.sleep(.02)
                self.assertGreaterEqual(first.snapshot()["pending"], 1)
                self.assertGreater(first.snapshot()["outbox_pending_bytes"], 0)
                self.assertIsNotNone(first.snapshot()["oldest_pending_age_seconds"])

            # A new process must reconcile durable count, UTF-8 payload bytes,
            # and oldest event age before attempting its first replay.
            with self._writer(path, unavailable_database) as restarted_outage:
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline and restarted_outage.snapshot()["status"] != "error":
                    time.sleep(.01)
                restarted_state = restarted_outage.snapshot()
                self.assertGreaterEqual(restarted_state["pending"], 1)
                self.assertGreater(restarted_state["outbox_pending_bytes"], 0)
                self.assertIsNotNone(restarted_state["oldest_pending_age_seconds"])

            with self._writer(path, self.session_factory) as recovered:
                self._wait_drained(recovered)
                with self.session_factory() as session:
                    track = session.scalar(select(VehicleTrack).where(VehicleTrack.session_id == sid))
                    self.assertEqual(track.source_track_id, 902)
                    self.assertEqual(track.observed_label, "truck")

    def test_motion_tracker_confirmation_retention_end_and_session_scoping(self):
        self._check_motion_tracker_confirmation_retention_end_and_session_scoping('motion_v1')

    def test_motion_v2_confirmation_retention_end_and_session_scoping(self):
        self._check_motion_tracker_confirmation_retention_end_and_session_scoping('motion_v2')

    def test_historical_and_new_motion_revisions_replay_from_existing_outbox(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'outbox.sqlite'
            writer = TrackWriter('unused', path, session_factory=self.session_factory)
            writer.prepare_capture(self.camera_id, self.model_id)
            start = datetime(2026, 11, 6, 12, tzinfo=timezone.utc)
            session_ids = []
            with closing(sqlite3.connect(path)) as outbox:
                outbox.execute('CREATE TABLE track_outbox ('
                               'id INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT NOT NULL, created_at TEXT NOT NULL)')
                for algorithm in ('motion_v1', 'motion_v2'):
                    sid = uuid4()
                    session_ids.append(sid)
                    tracking = {'algorithm':algorithm, 'min_hits':3, 'max_lost_seconds':1.5, 'ended_ids':[]}
                    tentative = {'track_id':f'{sid}:1', 'label':'car', 'confidence':0.9,
                                 'box':[0.1, 0.2, 0.3, 0.4], 'confirmed':False, 'track_hits':1,
                                 'first_frame_id':1, 'first_seen_at':start.isoformat()}
                    confirmed = {**tentative, 'confirmed':True, 'track_hits':3}
                    for frame_id, objects, ended_ids in (
                            (1, [tentative], []), (3, [confirmed], []), (4, [], [f'{sid}:1'])):
                        self.assertTrue(writer.submit_frame(
                            self.camera_id, sid, frame_id, start + timedelta(seconds=frame_id / 30), objects,
                            tracking={**tracking, 'ended_ids':ended_ids}))
                        writer._store_outbox(outbox, writer._queue.get_nowait())
                        writer._queue.task_done()
                    self.assertTrue(writer.end_session(sid, 'stopped'))
                    writer._store_outbox(outbox, writer._queue.get_nowait())
                    writer._queue.task_done()
                self.assertEqual(outbox.execute('SELECT COUNT(*) FROM track_outbox').fetchone()[0], 8)
            # A new writer must consume the existing journal in its stored order.
            with self._writer(path, self.session_factory) as recovered:
                self._wait_drained(recovered)
                with self.session_factory() as session:
                    for sid in session_ids:
                        tracks = session.scalars(select(VehicleTrack).where(VehicleTrack.session_id == sid)).all()
                        self.assertEqual(len(tracks), 1)
                        track = tracks[0]
                        self.assertEqual(track.source_track_id, 1)
                        self.assertEqual(track.observation_count, 3)
                        self.assertEqual((track.first_frame_id, track.last_frame_id), (1, 3))
                        self.assertEqual(track.end_reason, 'tracker_lost')
                        self.assertEqual(track.ended_at, track.last_seen_at)
                        analysis = session.get(AnalysisSession, sid)
                        self.assertEqual(analysis.last_frame_id, 4)
                        self.assertEqual(analysis.end_reason, 'stopped')
                        self.assertIsNotNone(analysis.ended_at)

    def _check_motion_tracker_confirmation_retention_end_and_session_scoping(self, algorithm):
        with tempfile.TemporaryDirectory() as temp:
            with self._writer(Path(temp) / "outbox.sqlite", self.session_factory) as writer:
                writer.prepare_capture(self.camera_id, self.model_id)
                sid = uuid4()
                start = datetime(2026, 11, 6, 12, tzinfo=timezone.utc)
                tracking = {"algorithm": algorithm, "ended_ids": [], "max_lost_seconds": 1.5, "min_hits": 3}

                def send(frame_id, objects=(), ended=()):
                    meta = {**tracking, "ended_ids": [f"{sid}:{track_id}" for track_id in ended]}
                    writer.submit_frame(self.camera_id, sid, frame_id, start + timedelta(seconds=frame_id / 30), list(objects), tracking=meta)
                    self._wait_drained(writer)

                def obj(track_id, hits, confirmed, first_id=1):
                    return {"track_id": f"{sid}:{track_id}", "label": "person", "confidence": .91,
                            "box": [.1, .2, .3, .4], "confirmed": confirmed, "track_hits": hits,
                            "first_frame_id": first_id, "first_seen_at": start.isoformat()}

                send(1, [obj(5, 1, False)])
                send(2, [obj(5, 2, False)])
                with self.session_factory() as session:
                    self.assertEqual(session.scalars(select(VehicleTrack).where(VehicleTrack.session_id == sid)).all(), [])
                send(3, [obj(5, 3, True)])
                for frame_id in range(4, 16):
                    send(frame_id)
                send(16, [obj(5, 15, True)])  # reacquired inside 1.5s retention, even after >11 missed frames
                with self.session_factory() as session:
                    track = session.scalar(select(VehicleTrack).where(VehicleTrack.session_id == sid))
                    self.assertEqual(track.observation_count, 15)
                    self.assertEqual(track.started_at, start)
                    self.assertEqual(track.first_frame_id, 1)
                    self.assertIsNone(track.ended_at)
                send(17, ended=[5])
                with self.session_factory() as session:
                    track = session.scalar(select(VehicleTrack).where(VehicleTrack.session_id == sid))
                    self.assertEqual(track.ended_at, track.last_seen_at)
                    self.assertEqual(track.end_reason, "tracker_lost")
                    self.assertEqual(track.last_frame_id, 16)
                send(18, [obj(5, 20, True)])  # an ended ID cannot be reopened
                send(19, [obj(6, 3, True, first_id=19)])

                sid2 = uuid4()
                # Bind a new analysis session without changing camera/model; same numeric ID is a distinct row.
                send2 = {**tracking}
                writer.submit_frame(self.camera_id, sid2, 1, start + timedelta(minutes=1),
                                    [{"track_id": f"{sid2}:6", "label": "person", "confidence": .9,
                                      "box": [.2, .2, .4, .4], "confirmed": True, "track_hits": 3,
                                      "first_frame_id": 1, "first_seen_at": start.isoformat()}],
                                    tracking=send2)
                self._wait_drained(writer)
                writer.end_session(sid2, "stopped")
                self._wait_drained(writer)
                with self.session_factory() as session:
                    rows = session.scalars(select(VehicleTrack).where(VehicleTrack.source_track_id == 6)).all()
                    self.assertEqual({row.session_id for row in rows}, {sid, sid2})
                    old_id = session.scalar(select(VehicleTrack).where(VehicleTrack.session_id == sid, VehicleTrack.source_track_id == 5))
                    self.assertEqual(old_id.observation_count, 15)
                    self.assertEqual(old_id.end_reason, "tracker_lost")

    @contextmanager
    def _writer(self, path, session_factory):
        writer = TrackWriter("unused", path, session_factory=session_factory)
        writer.open()
        try:
            yield writer
        finally:
            writer.close(timeout=2)

    @staticmethod
    def _wait_drained(writer, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = writer.snapshot()
            if state["pending"] == 0 and state["error"] is None:
                return
            time.sleep(0.02)
        raise AssertionError(f"Persistence did not drain: {writer.snapshot()}")


if __name__ == "__main__":
    unittest.main()
