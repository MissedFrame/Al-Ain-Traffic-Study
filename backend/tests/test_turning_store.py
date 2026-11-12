"""Real PostgreSQL/outbox tests for atomic, pinned, replayable turning counts."""
from contextlib import contextmanager
from copy import deepcopy
from datetime import timedelta
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import func,select
from postgres_test_helper import isolated_postgres_schema
from test_turning_engine import config,box,T0,NORTH_SOUTH
from traffic_api.models import (AnalysisSession,Site,Camera,ModelVersion,VehicleClass,TurningConfiguration,
    TurningSession,TurningEvent,TurningTrackState,TurningCoverageBucket)
from traffic_api.persistence import LABEL_CODES,TrackWriter
from traffic_api.turning_engine import config_sha256
from traffic_api.turning_store import capture_context

@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'),'requires explicitly scoped isolated PostgreSQL')
class TurningStoreTests(unittest.TestCase):
    def setUp(self):
        self.writers=[]
        self.scope=isolated_postgres_schema(before_cleanup=self.stop_writers)
        self.schema,self.engine,self.sessions=self.scope.__enter__()
        with self.sessions() as db:
            site=Site(name='TMD synthetic test',timezone_name='Asia/Dubai')
            model=ModelVersion(version=uuid4().hex,weights_ref='generated observations; no inference',license_id='test',settings={})
            db.add_all([site,model]);db.flush()
            camera=Camera(site_id=site.id,name='Offline metadata only',media_path='tmd-test')
            db.add(camera);db.flush()
            cfg=config();row=TurningConfiguration(camera_id=camera.id,name='Test topology',version=1,enabled=True,
                                                  config=cfg,config_sha256=config_sha256(cfg))
            db.add(row)
            for code in LABEL_CODES.values():db.add(VehicleClass(code=code,label=code))
            db.commit()
            self.camera,self.model,self.configuration=camera.id,model.id,row.id
            self.context=capture_context(db,self.camera)
        self.sid=uuid4()

    def stop_writers(self):
        for writer in self.writers:writer.close(timeout=5)
        return all(writer._thread is None or not writer._thread.is_alive() for writer in self.writers)

    def tearDown(self):self.scope.__exit__(None,None,None)

    @contextmanager
    def writer(self,path,context=True):
        writer=TrackWriter('isolated-session-factory',path,session_factory=self.sessions)
        self.writers.append(writer);writer.open()
        writer.prepare_capture(self.camera,self.model,turning_context=self.context if context else None)
        try:yield writer
        finally:
            writer.close(timeout=5)
            self.assertFalse(writer._thread.is_alive(),'writer must stop before owned schema cleanup')

    def send(self,writer,number,point,*,seconds=None,label='car',confirmed_at=3,duplicate_person=False):
        objects=[]
        if point is not None:
            obj={'track_id':f'{self.sid}:1','label':label,'confidence':.9,'box':box(*point),
                 'confirmed':number>=confirmed_at,'track_hits':number,'first_frame_id':1,'first_seen_at':T0.isoformat()}
            objects=[obj,{**obj,'label':'person'}] if duplicate_person else [obj]
        self.assertTrue(writer.submit_frame(self.camera,self.sid,number,
            T0+timedelta(seconds=seconds if seconds is not None else (number-1)*.1),objects,
            tracking={'algorithm':'motion_v2','min_hits':3,'max_lost_seconds':1.5,'ended_ids':[]}))

    def drain(self,writer):
        end=time.monotonic()+10
        while time.monotonic()<end:
            snapshot=writer.snapshot()
            if snapshot['pending']==0 and snapshot['error'] is None:
                self.assertEqual(snapshot['dropped_count'],0);return
            time.sleep(.01)
        self.fail(str(writer.snapshot()))

    def events(self):
        with self.sessions() as db:return db.scalars(select(TurningEvent).order_by(TurningEvent.entered_at)).all()

    def test_real_trip_replay_and_session_close(self):
        with tempfile.TemporaryDirectory() as folder,self.writer(Path(folder)/'outbox.sqlite') as writer:
            for n,point in enumerate(NORTH_SOUTH,1):self.send(writer,n,point)
            self.drain(writer);rows=self.events();self.assertEqual(len(rows),1)
            original=rows[0].id
            for n,point in enumerate(NORTH_SOUTH,1):self.send(writer,n,point)
            self.drain(writer);self.assertEqual(self.events()[0].id,original)
            self.assertTrue(writer.end_session(self.sid,'turning_test'));self.drain(writer)
            with self.sessions() as db:
                self.assertEqual(db.get(AnalysisSession,self.sid).last_frame_id,8)
                self.assertIsNotNone(db.get(AnalysisSession,self.sid).ended_at)
                self.assertEqual(db.scalar(select(func.sum(TurningCoverageBucket.analysed_frames))),8)
                self.assertEqual(db.scalar(select(func.count()).select_from(TurningTrackState)),0)
                self.assertEqual(db.get(TurningSession,self.sid).config,self.context['config'])

    def test_writer_restart_retains_pending_entry(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'outbox.sqlite'
            with self.writer(path) as writer:
                for n,point in enumerate(NORTH_SOUTH[:4],1):self.send(writer,n,point)
                self.drain(writer)
            with self.writer(path) as writer:
                for n,point in enumerate(NORTH_SOUTH[4:],5):self.send(writer,n,point)
                self.drain(writer)
        self.assertEqual(len(self.events()),1)

    def test_pruned_state_restores_ordinal_for_repeat(self):
        with tempfile.TemporaryDirectory() as folder,self.writer(Path(folder)/'outbox.sqlite') as writer:
            for n,point in enumerate(NORTH_SOUTH,1):self.send(writer,n,point)
            self.send(writer,9,None,seconds=1.3);self.drain(writer)
            with self.sessions() as db:self.assertEqual(db.scalar(select(func.count()).select_from(TurningTrackState)),0)
            for n,point in enumerate(NORTH_SOUTH,10):self.send(writer,n,point,seconds=1.4+(n-10)*.1)
            self.drain(writer)
        self.assertEqual([e.occurrence_index for e in self.events()],[1,2])

    def test_unconfirmed_crossings_wait_for_track_fk_and_keep_entry_time(self):
        with tempfile.TemporaryDirectory() as folder,self.writer(Path(folder)/'outbox.sqlite') as writer:
            for n,point in enumerate(NORTH_SOUTH,1):self.send(writer,n,point,confirmed_at=9)
            self.drain(writer);self.assertEqual(self.events(),[])
            self.send(writer,9,(.5,.9),confirmed_at=9);self.drain(writer)
        rows=self.events();self.assertEqual(len(rows),1)
        self.assertEqual(rows[0].entry_frame_after,3)
        self.assertAlmostEqual((rows[0].entered_at-T0).total_seconds(),.15)

    def test_failure_after_count_writes_rolls_back_watermark_and_retries_once(self):
        faulted,release=threading.Event(),threading.Event()
        with tempfile.TemporaryDirectory() as folder,self.writer(Path(folder)/'outbox.sqlite') as writer:
            for n,point in enumerate(NORTH_SOUTH[:7],1):self.send(writer,n,point)
            self.drain(writer)
            original=writer._apply
            def fault(db,event):
                target=event.get('kind')=='frame' and event.get('frame_id')==8
                if target and faulted.is_set():
                    if not release.wait(5):raise RuntimeError('Test retry barrier expired')
                original(db,event)
                if target and not faulted.is_set():
                    faulted.set();raise RuntimeError('Injected turning failure after writes before commit')
            writer._apply=fault
            try:
                self.send(writer,8,NORTH_SOUTH[7])
                self.assertTrue(faulted.wait(5))
                with self.sessions() as db:
                    self.assertEqual(db.get(AnalysisSession,self.sid).last_frame_id,7)
                    self.assertEqual(db.scalar(select(func.count()).select_from(TurningEvent)),0)
                    self.assertEqual(db.scalar(select(func.sum(TurningCoverageBucket.analysed_frames))),7)
            finally:release.set()
            self.drain(writer)
            self.assertEqual(len(self.events()),1)

    def test_queued_revision_is_not_reinterpreted_after_replacement(self):
        with tempfile.TemporaryDirectory() as folder,self.writer(Path(folder)/'outbox.sqlite') as writer:
            for n,point in enumerate(NORTH_SOUTH[:4],1):self.send(writer,n,point)
            self.drain(writer)
            with self.sessions() as db:
                db.get(TurningConfiguration,self.configuration).enabled=False;db.flush()
                cfg=config();cfg['max_traversal_seconds']=240
                db.add(TurningConfiguration(camera_id=self.camera,name='Test topology',version=2,enabled=True,
                                           config=cfg,config_sha256=config_sha256(cfg)));db.commit()
            for n,point in enumerate(NORTH_SOUTH[4:],5):self.send(writer,n,point)
            self.drain(writer)
        self.assertEqual(self.events()[0].configuration_id,self.configuration)

    def test_people_bicycles_and_superseded_duplicate_motor_observation_not_counted(self):
        with tempfile.TemporaryDirectory() as folder,self.writer(Path(folder)/'outbox.sqlite') as writer:
            for n,point in enumerate(NORTH_SOUTH,1):self.send(writer,n,point,duplicate_person=True)
            self.drain(writer)
        self.assertEqual(self.events(),[])
        with self.sessions() as db:self.assertEqual(db.scalar(select(func.sum(TurningCoverageBucket.analysed_frames))),8)

    def test_legacy_unbound_stream_never_retrocounts(self):
        with tempfile.TemporaryDirectory() as folder,self.writer(Path(folder)/'outbox.sqlite',context=False) as writer:
            for n,point in enumerate(NORTH_SOUTH,1):self.send(writer,n,point)
            self.drain(writer)
        self.assertEqual(self.events(),[])
        with self.sessions() as db:self.assertEqual(db.scalar(select(func.count()).select_from(TurningSession)),0)

    def test_classification_is_completion_observation_not_inferred_entry_class(self):
        with tempfile.TemporaryDirectory() as folder,self.writer(Path(folder)/'outbox.sqlite') as writer:
            for n,point in enumerate(NORTH_SOUTH,1):self.send(writer,n,point,label='truck' if n>=7 else 'car')
            self.drain(writer)
        self.assertEqual(self.events()[0].observed_label,'truck')

    def test_checkpoint_flush_failure_rolls_back_events_state_coverage_and_watermark(self):
        from traffic_api.turning_store import flush_states
        faulted,release=threading.Event(),threading.Event()
        with tempfile.TemporaryDirectory() as folder,self.writer(Path(folder)/'outbox.sqlite') as writer:
            for n,point in enumerate(NORTH_SOUTH[:7],1):self.send(writer,n,point)
            self.drain(writer)
            def flush_fault(db):
                if faulted.is_set() and not release.wait(5):raise RuntimeError('Checkpoint retry barrier expired')
                flush_states(db)
                if not faulted.is_set():
                    faulted.set();raise RuntimeError('Injected after checkpoint SQL, before PG commit')
            with patch('traffic_api.turning_store.flush_states',side_effect=flush_fault):
                try:
                    self.send(writer,8,NORTH_SOUTH[7]);self.assertTrue(faulted.wait(5))
                    with self.sessions() as db:
                        self.assertEqual(db.get(AnalysisSession,self.sid).last_frame_id,7)
                        self.assertEqual(db.scalar(select(func.count()).select_from(TurningEvent)),0)
                        self.assertEqual(db.scalar(select(func.sum(TurningCoverageBucket.analysed_frames))),7)
                        self.assertEqual(db.scalar(select(TurningTrackState)).state['ordinal'],0)
                finally:release.set()
                self.drain(writer)
            self.assertEqual(len(self.events()),1)
            with self.sessions() as db:
                self.assertEqual(db.scalar(select(func.sum(TurningCoverageBucket.analysed_frames))),8)
                self.assertEqual(db.scalar(select(TurningTrackState)).state['ordinal'],1)

    def test_same_sqlalchemy_session_rollback_discards_transaction_cache(self):
        from traffic_api.turning_store import flush_states
        with tempfile.TemporaryDirectory() as folder:
            writer=TrackWriter('isolated',Path(folder)/'unused.sqlite',session_factory=self.sessions)
            def raw(number,point):
                return {'kind':'frame','session_id':str(self.sid),'camera_id':str(self.camera),'model_version_id':str(self.model),
                    'turning_context':self.context,'frame_id':number,'timestamp':(T0+timedelta(seconds=(number-1)*.1)).isoformat(),
                    'objects':[{'track_id':1,'label':'car','confidence':.9,'box':box(*point),'confirmed':number>=3,
                                'track_hits':number,'first_frame_id':1,'first_seen_at':T0.isoformat()}],
                    'tracking':{'algorithm':'motion_v2','min_hits':3,'max_lost_seconds':1.5,'ended_ids':[]}}
            with self.sessions() as db:
                for n,point in enumerate(NORTH_SOUTH[:4],1):writer._apply(db,raw(n,point))
                flush_states(db);db.rollback()
                for n,point in enumerate(NORTH_SOUTH[4:],5):writer._apply(db,raw(n,point))
                flush_states(db);db.commit()
        self.assertEqual(self.events(),[])
        with self.sessions() as db:self.assertEqual(db.scalar(select(func.sum(TurningCoverageBucket.analysed_frames))),4)

    def test_already_queued_burst_uses_small_outbox_without_avoidable_drops(self):
        with tempfile.TemporaryDirectory() as folder:
            writer=TrackWriter('isolated-session-factory',Path(folder)/'small.sqlite',
                               outbox_max_bytes=4096,session_factory=self.sessions)
            self.writers.append(writer)
            writer.prepare_capture(self.camera,self.model,turning_context=self.context)
            # Queue a deterministic burst before the worker starts. Each frame
            # fits, but two combined exceed this deliberately small budget.
            for n,point in enumerate(NORTH_SOUTH,1):self.send(writer,n,point)
            writer.open();self.drain(writer)
            self.assertEqual(len(self.events()),1)
            self.assertEqual(writer.snapshot()['dropped_count'],0)
            writer.close(timeout=5);self.assertFalse(writer._thread.is_alive())

if __name__=='__main__':unittest.main()
