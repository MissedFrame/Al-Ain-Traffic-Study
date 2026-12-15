"""Regression contract: bounded close ownership, ordered FULL journal, fair replay."""
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from traffic_api.persistence import TrackWriter
from traffic_api.analysis import CaptureStartBlocked
import test_analysis as fixtures
from test_api import FakeCamera, FakeAnalysis, FakePersistence
from traffic_api.main import create_app
from fastapi.testclient import TestClient


def unavailable():
    raise OSError('controlled isolated database outage')


def wait_for(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(.01)
    return False


class CloseFenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.writer = TrackWriter('isolated', Path(self.temp.name)/'outbox.sqlite',
                                  queue_size=1, batch_size=2, session_factory=unavailable)
        self.camera, self.model, self.sid = uuid4(), uuid4(), uuid4()
        self.writer.prepare_capture(self.camera, self.model)
        self.release = threading.Event()

    def tearDown(self):
        self.release.set()
        self.writer.close(timeout=3)
        self.assertFalse(self.writer._thread and self.writer._thread.is_alive())
        self.temp.cleanup()

    def send(self, n, sid=None):
        return self.writer.submit_frame(self.camera, sid or self.sid, n, datetime.now(timezone.utc), [])

    def rows(self):
        with closing(sqlite3.connect(self.writer.outbox_path)) as db:
            return [json.loads(row[0]) for row in db.execute('SELECT payload FROM track_outbox ORDER BY id')]

    def test_full_queue_close_slot_is_idempotent_and_bounded(self):
        self.assertTrue(self.send(1))
        self.assertTrue(self.writer.end_session(self.sid, 'stopped'))
        self.assertTrue(self.writer.end_session(self.sid, 'changed_duplicate'))
        self.assertFalse(self.writer.end_session(uuid4(), 'different'))
        self.assertEqual(self.writer.snapshot()['ingress_pending'], 2)
        self.assertEqual(self.writer._queue.qsize(), 1)
        self.assertFalse(self.send(2))
        self.assertFalse(self.send(1, uuid4()))
        with self.assertRaisesRegex(RuntimeError, 'prior_session_close_pending'):
            self.writer.prepare_capture(uuid4(), uuid4())
        self.writer.open()
        self.assertTrue(wait_for(lambda:self.writer.snapshot()['session_close']['state']=='journaled'))
        rows = self.rows()
        self.assertEqual([r['kind'] for r in rows], ['frame','end'])
        self.assertEqual(rows[-1]['reason'], 'stopped')
        self.assertNotIn('_ingress_sequence', rows[0])
        self.writer.prepare_capture(uuid4(), uuid4())
        self.assertFalse(self.writer.snapshot()['capture_start_blocked'])

    def test_dequeued_failed_prefix_cannot_disappear_or_be_overtaken(self):
        entered = threading.Event()
        original = self.writer._store_outbox
        def fault(db, event):
            if event.get('frame_id') == 1 and not self.release.is_set():
                entered.set()
                raise sqlite3.OperationalError('injected local failure')
            return original(db,event)
        self.writer._store_outbox = fault
        self.writer.open()
        self.assertTrue(self.send(1))
        self.assertTrue(entered.wait(2))
        self.assertTrue(self.send(2))
        self.assertTrue(self.writer.end_session(self.sid,'stopped'))
        self.assertTrue(wait_for(lambda:self.writer.snapshot()['session_close']['state']=='error'))
        state = self.writer.snapshot()
        self.assertEqual(state['ingress_pending'],3)
        self.assertEqual(state['dropped_count'],0)
        self.assertEqual(self.rows(),[])
        stopped = self.writer.close(timeout=.01)
        self.assertFalse(stopped['completed'])
        self.assertTrue(stopped['worker_alive'])
        self.assertEqual(stopped['ingress_pending'],3)
        self.release.set()
        self.assertTrue(wait_for(lambda:not self.writer._thread.is_alive()))
        self.assertTrue(self.writer.close(timeout=0)['completed'])
        self.assertEqual([(r['kind'],r.get('frame_id')) for r in self.rows()],
                         [('frame',1),('frame',2),('end',None)])

    def test_close_failure_keeps_gate_until_full_commit_retry(self):
        original = self.writer._store_outbox
        def fault(db,event):
            if event['kind']=='end' and not self.release.is_set():
                raise sqlite3.OperationalError('close full commit unavailable')
            return original(db,event)
        self.writer._store_outbox=fault
        self.assertTrue(self.send(1))
        self.writer.end_session(self.sid,'stopped')
        self.writer.open()
        self.assertTrue(wait_for(lambda:self.writer.snapshot()['session_close']['state']=='error'))
        self.assertEqual([r['kind'] for r in self.rows()],['frame'])
        self.assertTrue(self.writer.snapshot()['capture_start_blocked'])
        self.release.set()
        self.assertTrue(wait_for(lambda:self.writer.snapshot()['session_close']['state']=='journaled'))
        self.assertFalse(self.writer.snapshot()['capture_start_blocked'])
        self.assertFalse(self.send(2))

    def test_shutdown_success_means_local_journal_not_pg_delivery(self):
        self.assertTrue(self.send(1))
        self.writer.end_session(self.sid,'stopped')
        self.writer.open()
        result=self.writer.close(timeout=2)
        self.assertTrue(result['completed'])
        self.assertFalse(result['worker_alive'])
        self.assertEqual(result['journal_pending'],2)
        self.assertEqual(result['session_close']['state'],'journaled')
        with closing(sqlite3.connect(self.writer.outbox_path)) as db:
            self.assertEqual(db.execute('PRAGMA journal_mode').fetchone()[0],
                             self.writer.snapshot()['sqlite_journal_mode'])

    def test_never_opened_shutdown_does_not_claim_accepted_ingress_completed(self):
        self.assertTrue(self.send(1))
        self.assertFalse(self.writer.close(timeout=0)['completed'])
        self.writer.open()


class SupervisorCloseTests(unittest.TestCase):
    setUp=fixtures.AnalysisSupervisorTests.setUp
    tearDown=fixtures.AnalysisSupervisorTests.tearDown
    make_supervisor=fixtures.AnalysisSupervisorTests.make_supervisor
    make_job=fixtures.AnalysisSupervisorTests.make_job
    start_worker=fixtures.AnalysisSupervisorTests.start_worker
    wait_for=staticmethod(fixtures.AnalysisSupervisorTests.wait_for)
    ready_message=staticmethod(fixtures.AnalysisSupervisorTests.ready_message)
    frame_message=staticmethod(fixtures.AnalysisSupervisorTests.frame_message)

    def test_stop_retains_rejected_owner_and_blocks_start_rebind_recovery(self):
        accepted=threading.Event(); attempts=[]
        def close(sid,reason):
            attempts.append((sid,reason));return accepted.is_set()
        status={'session_close':{'session_id':None,'state':'none','error':None}}
        supervisor=self.make_supervisor(session_consumer=close, session_close_status=lambda:status)
        try:
            process,sid=self.start_worker(supervisor)
            result=supervisor.stop()
            self.assertTrue(process.terminated)
            self.assertEqual(result['state'],'stopped')
            self.assertIsNone(result['session_id'])
            self.assertTrue(result['capture_start_blocked'])
            with self.assertRaises(CaptureStartBlocked):supervisor.start()
            with self.assertRaises(CaptureStartBlocked):supervisor.bind_study_camera(str(uuid4()))
            self.assertEqual(attempts[0],(sid,'stopped'))
            accepted.set()
            status['session_close']={'session_id':sid,'state':'pending','error':None}
            with self.assertRaises(CaptureStartBlocked):supervisor.start()
            status['session_close']['state']='journaled'
            supervisor.start()
            self.assertTrue(self.wait_for(lambda:len(self.factory.processes)==2))
        finally:
            accepted.set();status['session_close']['state']='journaled';supervisor.close()

    def test_automatic_recovery_waits_for_journal_and_stop_stays_immediate(self):
        status={'session_close':{'session_id':None,'state':'none','error':None}}
        def close(sid,reason):
            status['session_close']={'session_id':sid,'state':'pending','error':None};return True
        supervisor=self.make_supervisor(session_consumer=close,session_close_status=lambda:status,
                                         clock=self.clock)
        try:
            process,sid=self.start_worker(supervisor)
            process.crash()
            self.assertTrue(self.wait_for(lambda:supervisor.snapshot()['capture_start_blocked']))
            self.clock.advance(10);supervisor._wake.set();time.sleep(.08)
            self.assertEqual(len(self.factory.processes),1)
            status['session_close']['state']='journaled';supervisor._wake.set()
            self.assertTrue(self.wait_for(lambda:len(self.factory.processes)==2))
        finally:supervisor.close()

    def test_receipt_is_server_owned_event_time_preserved_and_ttl_monotonic(self):
        supervisor=self.make_supervisor(clock=self.clock)
        try:
            process,sid=self.start_worker(supervisor)
            process.emit(self.ready_message(sid))
            process.emit(self.frame_message(sid,timestamp='2001-01-01T00:00:00Z', received_at='2099-01-01T00:00:00Z'))
            self.assertTrue(self.wait_for(lambda:supervisor.latest()['frame'] is not None))
            frame=supervisor.latest()['frame']
            self.assertTrue(frame['timestamp'].startswith('2001-01-01'))
            receipt=datetime.fromisoformat(frame['received_at'].replace('Z','+00:00'))
            self.assertLess(abs((datetime.now(timezone.utc)-receipt).total_seconds()),2)
            self.clock.advance(10)
            self.assertIsNone(supervisor.latest()['frame'])
        finally:supervisor.close()


class CloseApiTests(unittest.TestCase):
    def test_blocked_start_restart_and_context_prepare_leave_capture_unstarted(self):
        camera,analysis,persistence=FakeCamera(),FakeAnalysis(),FakePersistence()
        persistence.snapshot=lambda:{'capture_start_blocked':True,'session_close':{
            'session_id':str(uuid4()),'state':'pending','error':None}}
        app=create_app(camera,lambda:{'status':'ok'},lambda:{'status':'ok'},analysis,persistence=persistence)
        with TestClient(app,client=('127.0.0.1',50000)) as client:
            for path in ('/api/camera/start','/api/camera/restart','/api/analysis/restart'):
                response=client.post(path,json={})
                self.assertEqual(response.status_code,409)
                self.assertEqual(response.json()['detail']['code'],'prior_session_close_pending')
            self.assertNotIn('prepare',persistence.calls)
            self.assertNotIn('start',camera.calls)
            self.assertEqual(client.post('/api/camera/stop',json={}).status_code,200)
            self.assertIn('stop',camera.calls)


import os
from sqlalchemy import event as sql_event, func, select, update
from traffic_api.models import AnalysisSession, VehicleTrack, AssessmentDelivery
import test_persistence as pg_fixtures
import test_assessment_persistence as assessment_fixtures


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), 'explicit isolated PostgreSQL required')
class ReplayFencePostgresTests(unittest.TestCase):
    setUp=pg_fixtures.TrackPersistencePostgresTests.setUp
    tearDown=pg_fixtures.TrackPersistencePostgresTests.tearDown

    def make_writer(self,path,*,batch_size=2):
        writer=TrackWriter('isolated',path,batch_size=batch_size,session_factory=self.session_factory)
        writer.prepare_capture(self.camera_id,self.model_id)
        return writer

    def local(self,path, factory=sqlite3.Connection):
        db=sqlite3.connect(path,factory=factory)
        db.execute('CREATE TABLE track_outbox (id INTEGER PRIMARY KEY AUTOINCREMENT,payload TEXT NOT NULL,created_at TEXT NOT NULL)')
        return db

    def frame(self,sid,n):
        return {'kind':'frame','camera_id':str(self.camera_id),'model_version_id':str(self.model_id),
            'session_id':str(sid),'frame_id':n,'timestamp':datetime.now(timezone.utc).isoformat(),
            'objects':[{'track_id':1,'label':'car','confidence':.9,'box':[.1,.1,.9,.9]}]}

    def test_replay_quantum_preserves_sqlite_order_and_pg_frame_watermark(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'bounded.sqlite';writer=self.make_writer(path);sid=uuid4()
            with closing(self.local(path)) as db:
                for n in range(1,6):writer._store_outbox(db,self.frame(sid,n))
                result=writer._replay(db)
                self.assertEqual(result,{'processed':2,'remaining':3})
                self.assertEqual([json.loads(r[0])['frame_id'] for r in db.execute('SELECT payload FROM track_outbox ORDER BY id')],[3,4,5])
                with self.session_factory() as pg:
                    self.assertEqual(pg.get(AnalysisSession,sid).last_frame_id,2)
                    self.assertEqual(pg.scalar(select(VehicleTrack.observation_count)),2)
                self.assertEqual(writer._replay(db),{'processed':2,'remaining':1})
                self.assertEqual(writer._replay(db),{'processed':1,'remaining':0})
                with self.session_factory() as pg:
                    self.assertEqual(pg.get(AnalysisSession,sid).last_frame_id,5)
                    self.assertEqual(pg.scalar(select(VehicleTrack.observation_count)),5)

    def test_ack_commit_failure_rolls_back_local_delete_after_real_pg_commit(self):
        class FailAck(sqlite3.Connection):
            fail_ack=False
            def commit(db):
                if db.fail_ack:
                    db.fail_ack=False
                    raise sqlite3.OperationalError('injected acknowledgement commit fault')
                return super().commit()
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'ack.sqlite';writer=self.make_writer(path);sid=uuid4()
            with closing(self.local(path,FailAck)) as db:
                writer._store_outbox(db,self.frame(sid,1));db.fail_ack=True
                with self.assertRaisesRegex(sqlite3.OperationalError,'acknowledgement'):writer._replay(db)
                self.assertEqual(db.execute('SELECT COUNT(*) FROM track_outbox').fetchone()[0],1)
                self.assertFalse(db.in_transaction)
                with self.session_factory() as pg:
                    self.assertEqual(pg.get(AnalysisSession,sid).last_frame_id,1)
                    self.assertEqual(pg.scalar(select(VehicleTrack.observation_count)),1)
                self.assertEqual(writer._replay(db),{'processed':1,'remaining':0})
                with self.session_factory() as pg:self.assertEqual(pg.scalar(select(VehicleTrack.observation_count)),1)

    def test_startup_backlog_yields_to_ingress_close_before_first_pg_quantum(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'fair.sqlite';writer=self.make_writer(path);sid=uuid4()
            with closing(self.local(path)) as db:
                for n in range(1,21):writer._store_outbox(db,self.frame(sid,n))
            self.assertTrue(writer.submit_frame(self.camera_id,sid,21,datetime.now(timezone.utc),[]))
            self.assertTrue(writer.end_session(sid,'stopped'))
            entered,release=threading.Event(),threading.Event();original=writer._apply
            def slow_apply(db,event):
                entered.set()
                if not release.wait(3):raise RuntimeError('test PG gate expired')
                return original(db,event)
            writer._apply=slow_apply
            writer.open()
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(writer.snapshot()['session_close']['state'],'journaled')
                self.assertEqual(writer.snapshot()['ingress_pending'],0)
                with closing(sqlite3.connect(path)) as db:
                    rows=[json.loads(r[0]) for r in db.execute('SELECT payload FROM track_outbox ORDER BY id')]
                self.assertEqual(len(rows),22)
                self.assertEqual(rows[-1]['kind'],'end')
                self.assertFalse(writer.close(timeout=.01)['completed'])
            finally:
                release.set()
                result=writer.close(timeout=3)
                self.assertTrue(result['completed'])
                self.assertGreater(result['journal_pending'],0)


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), 'explicit isolated PostgreSQL required')
class IdleRecoveryPostgresTests(unittest.TestCase):
    setUp=assessment_fixtures.AssessmentPostgresTests.setUp
    tearDown=assessment_fixtures.AssessmentPostgresTests.tearDown
    register=assessment_fixtures.AssessmentPostgresTests.register
    frame=assessment_fixtures.AssessmentPostgresTests.frame

    def test_idle_due_delivery_recovers_without_enabled_classifier_or_health_scan(self):
        from traffic_api import assessments
        with self.factory() as pg:
            self.register(pg);assessments.apply_assessment(pg,self.event);pg.commit()
        queries=[]
        def record(c,cur,statement,parameters,context,many):queries.append(statement)
        sql_event.listen(self.engine,'before_cursor_execute',record)
        try:
            with closing(sqlite3.connect(self.writer.outbox_path)) as db:
                db.execute('CREATE TABLE track_outbox (id INTEGER PRIMARY KEY AUTOINCREMENT,payload TEXT NOT NULL,created_at TEXT NOT NULL)')
                self.writer._assessment_health_at=time.monotonic()+60
                self.writer._replay(db)
                with self.factory() as pg:
                    pending=pg.get(AssessmentDelivery,self.event['event_id'])
                    self.assertEqual(pending.attempts,1)
                    self.frame(pg)
                    pg.execute(update(AssessmentDelivery).values(checked_at=datetime.now(timezone.utc)))
                    pg.commit()
                queries.clear()
                for _ in range(20):self.writer._replay(db)
                self.assertEqual(queries,[],'not due means no SQL, independent of the classifier toggle')
                time.sleep(1.05)
                self.writer._replay(db)
                self.assertFalse(any('GROUP BY' in q.upper() for q in queries),'health scan remains separately throttled')
                with self.factory() as pg:
                    self.assertEqual(pg.get(AssessmentDelivery,self.event['event_id']).state,'attached')
        finally:sql_event.remove(self.engine,'before_cursor_execute',record)
