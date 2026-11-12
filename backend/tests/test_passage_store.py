"""Real production writer tests in opt-in disposable PostgreSQL schemas."""
from contextlib import contextmanager
from datetime import timedelta
import os
from pathlib import Path
import tempfile
import threading
import time
from uuid import uuid4
import unittest

from sqlalchemy import func, select

from postgres_test_helper import isolated_postgres_schema
from test_passage_engine import config, box, T0
from traffic_api.models import (AnalysisSession, Camera, CountingLine, ModelVersion,
    PassageCoverageBucket, PassageEvent, PassageSession, PassageTrackState, Site, VehicleClass)
from traffic_api.passage_engine import config_sha256
from traffic_api.passage_store import capture_context
from traffic_api.persistence import LABEL_CODES, TrackWriter


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'),'requires explicit isolated PostgreSQL TEST_DATABASE_URL')
class PassageStoreTests(unittest.TestCase):
    def setUp(self):
        self.schema_context=isolated_postgres_schema()
        self.schema,self.engine,self.sessions=self.schema_context.__enter__()
        with self.sessions() as db:
            site=Site(name='Passage test',timezone_name='Asia/Dubai')
            model=ModelVersion(version=str(uuid4()),weights_ref='synthetic',license_id='test',settings={})
            db.add_all([site,model]);db.flush()
            camera=Camera(site_id=site.id,name='Synthetic metadata ONLY',media_path='passage-test')
            db.add(camera);db.flush()
            cfg=config()
            line=CountingLine(camera_id=camera.id,name='Test line',version=1,enabled=True,
                              config=cfg,config_sha256=config_sha256(cfg))
            db.add(line)
            for code in LABEL_CODES.values():db.add(VehicleClass(code=code,label=code))
            db.commit()
            self.camera,self.model,self.line=camera.id,model.id,line.id
            self.context=capture_context(db,self.camera)
        self.sid=uuid4()

    def tearDown(self):
        self.schema_context.__exit__(None,None,None)

    @contextmanager
    def writer(self, path, context=True):
        writer=TrackWriter('explicit-isolated-session-factory',path,session_factory=self.sessions)
        writer.open()
        writer.prepare_capture(self.camera,self.model,counting_context=self.context if context else None)
        try:yield writer
        finally:
            writer.close(timeout=5)
            self.assertFalse(writer._thread.is_alive(),'Test writer must stop before schema removal')

    def send(self,writer,number,y,*,sid=None,label='car',confirmed_at=3):
        sid=sid or self.sid
        objects=[] if y is None else [{'track_id':f'{sid}:1','label':label,'confidence':.9,
            'box':box(y),'confirmed':number>=confirmed_at,'track_hits':number,
            'first_frame_id':1,'first_seen_at':T0.isoformat()}]
        self.assertTrue(writer.submit_frame(self.camera,sid,number,
            T0+timedelta(seconds=(number-1)*.05),objects,
            tracking={'algorithm':'motion_v2','min_hits':confirmed_at,'max_lost_seconds':1.5,'ended_ids':[]}))

    def drained(self,writer):
        until=time.monotonic()+8
        while time.monotonic()<until:
            state=writer.snapshot()
            if not state['pending'] and state['error'] is None:
                self.assertEqual(state['dropped_count'],0)
                return
            time.sleep(.01)
        self.fail(f'Writer failed to drain: {writer.snapshot()}')

    def rows(self):
        with self.sessions() as db:
            return db.scalars(select(PassageEvent).order_by(PassageEvent.crossed_at)).all()

    def test_repeated_passages_event_times_idempotence_and_end_cleanup(self):
        with tempfile.TemporaryDirectory() as folder,self.writer(Path(folder)/'outbox.sqlite') as writer:
            for number,y in enumerate([.3,.3,.7,.7,.3,.3],1):self.send(writer,number,y)
            self.drained(writer)
            rows=self.rows()
            self.assertEqual([r.crossing_index for r in rows],[1,2])
            self.assertEqual(rows[0].crossed_at,T0+timedelta(seconds=.075))
            self.assertEqual(rows[1].crossed_at,T0+timedelta(seconds=.175))
            self.assertEqual(len({r.track_id for r in rows}),1)
            self.send(writer,6,.3)  # already committed frame redelivered
            self.drained(writer)
            self.assertEqual(len(self.rows()),2)
            with self.sessions() as db:
                self.assertEqual(db.scalar(select(func.sum(PassageCoverageBucket.frame_count))),6)
            self.assertTrue(writer.end_session(self.sid,'stopped'));self.drained(writer)
            with self.sessions() as db:
                self.assertEqual(db.scalar(select(func.count()).select_from(PassageTrackState)),0)
                self.assertEqual(db.get(AnalysisSession,self.sid).last_frame_id,6)
                self.assertEqual(db.get(AnalysisSession,self.sid).end_reason,'stopped')
            # Closing now freezes ingress before SQL, rather than accepting a
            # late frame and relying only on the SQL closed-session guard.
            self.assertFalse(writer.submit_frame(self.camera,self.sid,7,T0+timedelta(seconds=.3),[]))
            self.assertEqual(len(self.rows()),2)

    def test_pending_crossings_get_their_original_timestamps_after_late_confirmation(self):
        with tempfile.TemporaryDirectory() as folder,self.writer(Path(folder)/'outbox.sqlite') as writer:
            for number,y in enumerate([.3,.3,.7,.7,.3,.3,.7],1):
                self.send(writer,number,y,confirmed_at=8)
            self.drained(writer)
            self.assertEqual(self.rows(),[])
            self.send(writer,8,.7,confirmed_at=8);self.drained(writer)
            rows=self.rows()
            self.assertEqual(len(rows),3)
            self.assertEqual([r.frame_after for r in rows],[3,5,7])
            self.assertEqual(rows[0].crossed_at,T0+timedelta(seconds=.075))
            self.assertEqual(rows[-1].crossed_at,T0+timedelta(seconds=.275))

    def test_state_recovers_across_writer_restart_without_recounting_committed_frames(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'outbox.sqlite'
            with self.writer(path) as writer:
                for number,y in enumerate([.3,.3,.7,.7],1):self.send(writer,number,y)
                self.drained(writer)
            with self.writer(path) as writer:
                self.send(writer,4,.7)
                self.send(writer,5,.3)
                self.send(writer,6,.3)
                self.drained(writer)
            self.assertEqual([r.crossing_index for r in self.rows()],[1,2])

    def test_roll_back_counts_state_coverage_and_watermark_together_then_retry_once(self):
        faulted,allow_retry=threading.Event(),threading.Event()
        with tempfile.TemporaryDirectory() as folder,self.writer(Path(folder)/'outbox.sqlite') as writer:
            for number,y in enumerate([.3,.3,.7],1):self.send(writer,number,y)
            self.drained(writer)
            original=writer._apply
            def fault(db,event):
                target=event.get('kind')=='frame' and event.get('frame_id')==4
                if target and faulted.is_set():
                    if not allow_retry.wait(5):raise RuntimeError('Test barrier timed out')
                original(db,event)
                if target and not faulted.is_set():
                    faulted.set()
                    raise RuntimeError('Synthetic failure after all passage writes, before commit')
            writer._apply=fault
            try:
                self.send(writer,4,.7)
                self.assertTrue(faulted.wait(4))
                with self.sessions() as db:
                    self.assertEqual(db.scalar(select(func.count()).select_from(PassageEvent)),0)
                    self.assertEqual(db.get(AnalysisSession,self.sid).last_frame_id,3)
                    self.assertEqual(db.scalar(select(func.sum(PassageCoverageBucket.frame_count))),3)
            finally:allow_retry.set()
            self.drained(writer)
            self.assertEqual(len(self.rows()),1)
            with self.sessions() as db:
                self.assertEqual(db.get(AnalysisSession,self.sid).last_frame_id,4)
                self.assertEqual(db.scalar(select(func.sum(PassageCoverageBucket.frame_count))),4)

    def test_queued_snapshot_uses_old_line_after_a_new_revision_is_enabled(self):
        with tempfile.TemporaryDirectory() as folder,self.writer(Path(folder)/'outbox.sqlite') as writer:
            for number,y in enumerate([.3,.3],1):self.send(writer,number,y)
            self.drained(writer)
            with self.sessions() as db:
                db.get(CountingLine,self.line).enabled=False
                cfg=config(start=[.2,.8],end=[.8,.8])
                replacement=CountingLine(camera_id=self.camera,name='Test line',version=2,enabled=True,
                    config=cfg,config_sha256=config_sha256(cfg))
                db.add(replacement);db.commit()
                new_id=replacement.id
            self.send(writer,3,.7);self.send(writer,4,.7);self.drained(writer)
            rows=self.rows()
            self.assertEqual(len(rows),1)
            self.assertEqual(rows[0].line_id,self.line)
            self.assertNotEqual(rows[0].line_id,new_id)
            with self.sessions() as db:
                self.assertEqual(db.get(PassageSession,self.sid).context,self.context)

    def test_person_and_bicycle_stay_out_of_vehicle_totals_but_frames_are_observed(self):
        for label in ('person','bicycle'):
            with (self.subTest(label=label), tempfile.TemporaryDirectory() as folder,
                  self.writer(Path(folder)/'outbox.sqlite') as writer):
                self.sid=uuid4()
                for number,y in enumerate([.3,.3,.7,.7],1):self.send(writer,number,y,label=label)
                self.drained(writer)
        self.assertEqual(self.rows(),[])
        with self.sessions() as db:
            self.assertEqual(db.scalar(select(func.sum(PassageCoverageBucket.frame_count))),8)

    def test_legacy_unbound_frames_do_not_retroactively_create_counts(self):
        with tempfile.TemporaryDirectory() as folder,self.writer(Path(folder)/'outbox.sqlite',context=False) as writer:
            for number,y in enumerate([.3,.3,.7,.7],1):self.send(writer,number,y)
            self.drained(writer)
        self.assertEqual(self.rows(),[])
        with self.sessions() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(PassageSession)),0)
            self.assertEqual(db.scalar(select(func.count()).select_from(PassageCoverageBucket)),0)

    def test_duplicate_source_observations_use_same_last_wins_policy_as_tracks(self):
        with tempfile.TemporaryDirectory() as folder,self.writer(Path(folder)/'outbox.sqlite') as writer:
            for number,y in enumerate([.3,.3,.7,.7],1):
                obj={'track_id':f'{self.sid}:1','label':'car','confidence':.9,'box':box(y),
                     'confirmed':number>=3,'track_hits':number,'first_frame_id':1,'first_seen_at':T0.isoformat()}
                self.assertTrue(writer.submit_frame(self.camera,self.sid,number,
                    T0+timedelta(seconds=(number-1)*.05),[obj,{**obj,'label':'person'}],
                    tracking={'algorithm':'motion_v2','min_hits':3,'max_lost_seconds':1.5,'ended_ids':[]}))
            self.drained(writer)
        self.assertEqual(self.rows(),[])


if __name__=='__main__':unittest.main()
