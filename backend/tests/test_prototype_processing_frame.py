"""Real processing producer/getter/router; worker, persistence and journal inert.

No native child, SQL, schema, SQLite, camera, normal mainapp or inference runs.
These tests do not qualify real persistence or JPEG rendering; ROOT does that.
"""
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
from threading import Event
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError
from traffic_api.analysis import AnalysisSupervisor
from traffic_api.models import AnalysisSession, ModelVersion
from traffic_api.prototype_run_controller import (
    PrototypeRunController, PrototypeRunError, InputSpec, RunConfig, WorkerCommand,
    _RecordingProgressTimeout, run_config_sha256,
)
from traffic_api.prototype_run_api import create_prototype_run_router
from test_prototype_workflow_api import _contexts


def jpeg(tag=b'accepted-one'):
    # Complete 1x1 grayscale JPEG: unit quantizer, one-symbol DC0/EOB Huffman
    # tables, zero block and padding. COM changes bytes without re-encoding.
    return (bytes.fromhex('ffd8fffe')+(len(tag)+2).to_bytes(2,'big')+tag+
        bytes.fromhex('ffdb004300')+bytes([1])*64+bytes.fromhex('ffc0000b080001000101011100ffc40026')+
        bytes([0,1]+[0]*15+[0,16,1]+[0]*15+[0])+bytes.fromhex('ffda0008010100003f003fffd9'))


@contextmanager
def producer(scenario='accepted'):
    with tempfile.TemporaryDirectory(prefix='processing-observer-contract-') as temporary:
        root=Path(temporary).resolve();project=root/'verify/project';project.mkdir(parents=True)
        source=root/'inert-input';source.write_bytes(b'TEST_ONLY media boundary')
        model=root/'inert-model';model.write_bytes(b'TEST_ONLY model boundary')
        sha=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
        origin=datetime(2026,11,9,8,tzinfo=timezone.utc)
        item=InputSpec('fixture','Synthetic processing fixture',source,sha(source),str(uuid4()),model,sha(model),origin,'test',2)
        counting,turning=_contexts();camera=str(uuid4())
        config=RunConfig(1,camera,counting,turning,run_config_sha256(camera_id=camera,counting_context=counting,turning_context=turning))
        state=SimpleNamespace(submitted=[],accepted={},closed=set(),frames={},counts_queries=0,
            block_retention=False,retention_entered=Event(),release_retention=Event(),
            spawns=0,worker_blocked=Event(),release_worker=Event())
        class IdentitySession:
            def __enter__(self):return self
            def __exit__(self,*args):return False
            def execute(self,statement):
                return SimpleNamespace(one=lambda:(str(root/'private-pg/data'),'55437','prototype_demo','prototype_owner'))
            def get(self,entity,identity):
                if entity is ModelVersion:return SimpleNamespace(weights_sha256=item.model_sha256)
                if entity is AnalysisSession:
                    ids=state.accepted.get(str(identity),[])
                    return SimpleNamespace(last_frame_id=ids[-1] if ids else None,
                        ended_at=origin if str(identity) in state.closed else None)
                raise AssertionError('Unexpected database-boundary entity')
            def scalar(self,statement):state.counts_queries+=1;return 0
        class Writer:
            def __init__(self,*args,**kwargs):pass
            def prepare_capture(self,*args,**kwargs):pass
            def open(self):pass
            def submit_frame(self,camera,sid,frame_id,timestamp,objects,**kwargs):
                state.submitted.append((str(sid),frame_id,state.counts_queries))
                accepted=not (scenario=='rejected' and frame_id==20)
                if accepted:state.accepted.setdefault(str(sid),[]).append(frame_id)
                return accepted
            def snapshot(self):return {'journal_pending':0}
            def end_session(self,sid,reason):state.closed.add(str(sid));return True
            def close(self,**kwargs):return {'completed':True}
        class Journal:
            def __enter__(self):return self
            def __exit__(self,*args):return False
            def execute(self,statement):
                if statement.lower()!='select count(*) from track_outbox':raise AssertionError('Unexpected journal operation')
                return SimpleNamespace(fetchone=lambda:(0,))
        validator=AnalysisSupervisor(root/'never-python',root/'never-worker',model,'test://not-opened',root/'logs',
            lambda:False,requested_engine='openvino',requested_device='cpu',cpu_threads=6)
        class Executor:
            def spawn(self,command):
                state.spawns+=1
                blocking=scenario=='stoppable' and state.spawns==1
                sid=command.argv[command.argv.index('--session-id')+1]
                anchor=dict(schema_version=1,epoch='synthetic-processing',anchor_pts=500,time_base_num=1,
                    time_base_den=1000,anchor_utc='2026-11-09T08:00:00.000000Z',origin_kind='test',mapping_method='declared_offline_first_pts')
                rows=[dict(type='ready',session_id=sid,runtime_backend='openvino',execution_provider='OpenVINOCPU',
                    device='cpu',requested_device='cpu',fallback_reason=None)]
                for frame_id,pts,stamp,tag in ((10,500,'2026-11-09T08:00:00.000000Z',b'accepted-one'),
                        (20,530,'2026-11-09T08:00:00.030000Z',b'accepted-two')):
                    raw=b'\xff\xd8incomplete\xff\xd9' if scenario=='invalid_image' and frame_id==20 else jpeg(tag)
                    row=dict(type='frame',session_id=sid,frame_id=frame_id,timestamp=stamp,width=32,height=32,
                        inference_ms=1.,inference_fps=1.,objects=[],image_jpeg_base64=base64.b64encode(raw).decode(),
                        source_time=dict(epoch=anchor['epoch'],pts=pts,time_base_num=1,time_base_den=1000,observation_anchor=deepcopy(anchor)))
                    state.frames[(sid,frame_id)]=deepcopy(row);rows.append(row)
                class Pipe(io.StringIO):
                    def readline(self,*args):
                        line=super().readline(*args)
                        if not line and blocking:
                            state.worker_blocked.set()
                            if not state.release_worker.wait(5):raise AssertionError('Owned worker was not stopped')
                        return line
                child=SimpleNamespace(stdout=Pipe(''.join(json.dumps(row)+'\n' for row in rows)),stderr=io.StringIO(''),returncode=None if blocking else 0)
                child.poll=lambda:child.returncode
                return child
            def wait(self,child,timeout_seconds):return child.returncode
            def request_stop(self,child):child.returncode=0;state.release_worker.set()
            def kill(self,child):raise AssertionError('Finite worker already exited')
        def command(spec):
            receipt=root/'inert-launch.json'
            prefix=(str(project/'.toolchain/python/cpython-3.12-windows-x86_64-none/python.exe'),'-I','-S',
                str(root/'private_bootstrap.py'),'--',str(project/'vision/worker.py'))
            tail=('--input-file',str(source),'--device','cpu','--engine','openvino','--weights',str(model),
                '--session-id',spec.session_id,'--offline-origin','2026-11-09T08:00:00Z','--offline-origin-kind','test',
                '--tracker','motion','--input-size','640','--cpu-threads','6','--cpu-core-type','performance',
                '--opencv-threads','1','--inference-requests','1','--max-frames','2','--pipelined-output')
            return WorkerCommand(prefix+tail,project,dict(PROTOTYPE_ENV='vision',PROTOTYPE_WORKER_LAUNCH_RECEIPT=str(receipt)),receipt)
        def retain(value,run_id,directory):
            if state.block_retention:
                state.retention_entered.set()
                if not state.release_retention.wait(5):raise AssertionError('Test did not release retention boundary')
            return dict(mode='retained_input_copy',sha256=item.input_sha256,bytes=source.stat().st_size,
                duration_seconds=None,duration_basis='unknown',manifest_sha256='a'*64)
        kwargs=dict(private_root=root,session_factory=IdentitySession,inputs={'fixture':item},run_config=config,
            command_factory=command,executor=Executor(),frame_validator=validator,retention_adapter=retain)
        with patch('traffic_api.prototype_run_controller.TrackWriter',Writer), \
                patch('traffic_api.prototype_run_controller.sqlite3.connect',return_value=Journal()):
            controller=PrototypeRunController(**kwargs)
            payload=dict(operation_id=str(uuid4()),input_id='fixture',expected_config_sha256=config.config_sha256)
            def join(run):
                thread=controller._live[run['run_id']].thread;thread.join(5)
                if thread.is_alive():raise AssertionError('Inert run did not finish')
                return controller.get_run(run['run_id'])
            try:
                yield SimpleNamespace(controller=controller,state=state,item=item,payload=payload,join=join,kwargs=kwargs,root=root)
            finally:
                state.release_retention.set()
                state.release_worker.set()
                if not controller.close(timeout=5)['completed']:raise AssertionError('Test controller failed to close')


class RecordingProgressTimeoutTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.timers = []
        self.timeouts = []
        module = 'traffic_api.prototype_run_controller'
        self.enterContext(patch(f'{module}.time', SimpleNamespace(monotonic=lambda: self.now)))
        self.enterContext(patch(f'{module}.threading.Timer', self.make_timer))

    def make_timer(self, delay, callback):
        timer = SimpleNamespace(due=self.now + delay, callback=callback, cancelled=False,
                                started=False)
        timer.start = lambda: setattr(timer, 'started', True)
        timer.cancel = lambda: setattr(timer, 'cancelled', True)
        self.timers.append(timer)
        return timer

    def create_timeout(self):
        watchdog = _RecordingProgressTimeout(lambda: self.timeouts.append(self.now))
        watchdog.start()
        return watchdog

    def fire_latest(self, now):
        self.now = now
        timer = self.timers[-1]
        self.assertTrue(timer.started)
        self.assertGreaterEqual(now, timer.due)
        timer.callback()

    def test_accepted_progress_extends_past_both_old_and_new_wall_boundaries(self):
        watchdog = self.create_timeout()
        self.assertEqual(self.timers[-1].due, 1800)
        self.now = 1799
        watchdog.progress()
        self.fire_latest(1800)
        self.assertEqual(self.timers[-1].due, 3599)
        self.now = 3500
        watchdog.progress()
        self.fire_latest(3599)
        self.assertEqual(self.timers[-1].due, 5300)
        self.assertEqual(self.timeouts, [])
        watchdog.cancel()
        self.assertTrue(self.timers[-1].cancelled)
        self.fire_latest(5300)  # A callback already scheduled at EOF is harmless.
        self.assertEqual(self.timeouts, [])

    def test_startup_and_mid_run_stalls_each_expire_once(self):
        self.create_timeout()
        self.fire_latest(1800)
        self.fire_latest(1801)
        self.assertEqual(self.timeouts, [1800])
        watchdog = self.create_timeout()
        self.now = 1900
        watchdog.progress()
        self.fire_latest(3601)
        self.assertEqual(self.timeouts, [1800])
        self.fire_latest(3700)
        watchdog.progress()  # Accepted output cannot revive an expired timer.
        self.fire_latest(3800)
        self.assertEqual(self.timeouts, [1800, 3700])


class ProcessingFrameControllerTests(unittest.TestCase):
    def finished(self,fixture):
        run=fixture.controller.start(fixture.payload);fixture.join(run);return run

    def test_actual_accepted_branch_retains_exact_latest_annotated_bytes_and_native_identity(self):
        with producer() as fixture:
            run=self.finished(fixture);value=fixture.controller.get_processing_frame(run['run_id']);frame=value['frame']
            raw=jpeg(b'accepted-two')
            self.assertEqual((frame['frame_id'],frame['session_id'],frame['camera_id']),(20,run['session_id'],run['camera_id']))
            self.assertEqual(frame['source_time'],dict(epoch='synthetic-processing',pts=530,time_base_num=1,time_base_den=1000))
            self.assertEqual((frame['image_width'],frame['image_height'],frame['source_frame_width'],frame['source_frame_height']),(1,1,32,32))
            self.assertEqual(base64.b64decode(frame['image_jpeg_base64']),raw)
            self.assertEqual((frame['image_bytes'],frame['image_sha256']),(len(raw),hashlib.sha256(raw).hexdigest()))
            self.assertEqual(value['accepted_status'],dict(processed_frames=2,accepted_frames=2,rejected_frames=0,journal_pending=0))
            self.assertEqual(value['durable'],dict(persisted_tracks=0,persisted_passages=0,persisted_turns=0,last_frame_id=20,session_closed=True))
            self.assertTrue(frame['test_only']);self.assertFalse(frame['field_accepted'])
            self.assertNotIn('objects',frame);self.assertNotIn('speed',frame)
            self.assertTrue(all(queries==0 for sid,number,queries in fixture.state.submitted),'Producer queried durable totals per frame')
            frame['source_time']['pts']=0
            self.assertEqual(fixture.controller.get_processing_frame(run['run_id'])['frame']['source_time']['pts'],530)

    def test_rejected_ingress_never_replaces_last_accepted_frame(self):
        with producer('rejected') as fixture:
            run=self.finished(fixture);value=fixture.controller.get_processing_frame(run['run_id'])
            self.assertEqual([number for sid,number,queries in fixture.state.submitted],[10,20])
            self.assertEqual(value['frame']['frame_id'],10)
            self.assertEqual(base64.b64decode(value['frame']['image_jpeg_base64']),jpeg(b'accepted-one'))
            self.assertEqual((value['accepted_status']['accepted_frames'],value['accepted_status']['rejected_frames']),(1,1))
            self.assertEqual(value['state'],'failed')

    def test_accepted_invalid_image_clears_availability_instead_of_relabelling_previous_image(self):
        with producer('invalid_image') as fixture:
            run=self.finished(fixture);value=fixture.controller.get_processing_frame(run['run_id'])
            self.assertEqual(value['accepted_status']['accepted_frames'],2)
            self.assertIsNone(value['frame']);self.assertEqual(value['frame_unavailable_reason'],'image_invalid')

    def test_reattachment_and_stop_freeze_but_new_admission_and_restart_do_not_reconstruct_images(self):
        with producer('stoppable') as fixture:
            run=fixture.controller.start(fixture.payload)
            self.assertTrue(fixture.state.worker_blocked.wait(3))
            old=fixture.controller.get_processing_frame(run['run_id'])
            self.assertEqual(fixture.controller.start(fixture.payload)['run_id'],run['run_id'])
            self.assertEqual(fixture.controller.get_processing_frame(run['run_id'])['frame'],old['frame'])
            fixture.controller.stop(run['run_id'])
            fixture.join(run)
            self.assertEqual(fixture.controller.get_processing_frame(run['run_id'])['frame'],old['frame'])
            fixture.state.block_retention=True
            newer=fixture.controller.start({**fixture.payload,'operation_id':str(uuid4())})
            self.assertTrue(fixture.state.retention_entered.wait(3))
            value=fixture.controller.get_processing_frame(newer['run_id'])
            self.assertIsNone(value['frame']);self.assertEqual(value['frame_unavailable_reason'],'awaiting_accepted_frame')
            older=fixture.controller.get_processing_frame(run['run_id'])
            self.assertIsNone(older['frame']);self.assertEqual(older['frame_unavailable_reason'],'not_retained')
            fixture.state.release_retention.set();fixture.join(newer)
            restarted=PrototypeRunController(**fixture.kwargs)
            try:
                value=restarted.get_processing_frame(newer['run_id'])
                self.assertIsNone(value['frame']);self.assertEqual(value['frame_unavailable_reason'],'not_retained')
            finally:self.assertTrue(restarted.close(timeout=1)['completed'])

    def test_image_and_metadata_defences_are_bounded_without_io_or_validator_reentry(self):
        with producer() as fixture:
            run=self.finished(fixture)
            frame=fixture.state.frames[(run['session_id'],20)]
            bad=[{**frame,'image_jpeg_base64':'%'},
                {**frame,'image_jpeg_base64':base64.b64encode(b'x'*(1024*1024+1)).decode()},
                {**frame,'source_time':{**frame['source_time'],'epoch':'x'*257}}]
            for row in bad:
                fixture.controller._publish_processing_frame(run['run_id'],fixture.item,row)
                value=fixture.controller.get_processing_frame(run['run_id'])
                self.assertIsNone(value['frame']);self.assertEqual(value['frame_unavailable_reason'],'image_invalid')
            with patch.object(fixture.controller._validator,'_validate_frame',side_effect=AssertionError('Observer revalidated')), \
                    patch.object(fixture.controller,'_counts',side_effect=AssertionError('Producer queried DB')), \
                    patch.object(Path,'open',side_effect=AssertionError('Producer opened a file')):
                fixture.controller._publish_processing_frame(run['run_id'],fixture.item,frame)
            with patch('traffic_api.prototype_run_controller.PROCESSING_METADATA_BYTES',32):
                fixture.controller._publish_processing_frame(run['run_id'],fixture.item,frame)
            self.assertIsNone(fixture.controller.get_processing_frame(run['run_id'])['frame'])

    def test_counts_are_outside_lock_and_do_not_form_one_atomic_cut_with_image_or_progress(self):
        with producer() as fixture:
            run=self.finished(fixture);entered=Event();release=Event();published=Event()
            def counts(run_id):
                self.assertEqual(run_id,run['run_id']);entered.set()
                if not release.wait(3):raise AssertionError('Counts boundary remained blocked')
                return dict(persisted_tracks=9,persisted_passages=4,persisted_turns=1),7,False
            row=deepcopy(fixture.state.frames[(run['session_id'],20)]);row['frame_id']=49
            row['source_time']['pts']=560;row['timestamp']='2026-11-09T08:00:00.060000Z'
            def publish():fixture.controller._publish_processing_frame(run['run_id'],fixture.item,row);published.set()
            with patch.object(fixture.controller,'_counts',side_effect=counts),ThreadPoolExecutor(max_workers=2) as pool:
                result=pool.submit(fixture.controller.get_processing_frame,run['run_id'])
                self.assertTrue(entered.wait(2));pending=pool.submit(publish)
                try:self.assertTrue(published.wait(2),'Durable read held the processing-slot lock')
                finally:release.set()
                pending.result();value=result.result()
            self.assertEqual(value['frame']['frame_id'],20)
            self.assertEqual(value['accepted_status']['processed_frames'],2)
            self.assertEqual(value['durable'],dict(persisted_tracks=9,persisted_passages=4,persisted_turns=1,last_frame_id=7,session_closed=False))
            self.assertEqual(fixture.controller.get_processing_frame(run['run_id'])['frame']['frame_id'],49)

    def test_database_failure_is_503_not_fabricated_zero_and_does_not_change_status(self):
        with producer() as fixture:
            run=self.finished(fixture);before=fixture.controller.get_run(run['run_id'])
            with patch.object(fixture.controller,'_counts',side_effect=SQLAlchemyError('inert private SQL detail')):
                with self.assertRaises(PrototypeRunError) as caught:fixture.controller.get_processing_frame(run['run_id'])
            self.assertEqual((caught.exception.status_code,caught.exception.code),(503,'prototype_database_unavailable'))
            self.assertNotIn('private SQL',str(caught.exception));self.assertEqual(fixture.controller.get_run(run['run_id']),before)


class ProcessingFrameRouteTests(unittest.TestCase):
    def test_read_only_origin_guard_uuid_headers_and_sanitized_failures(self):
        run_id=str(uuid4());calls=[];controls=[]
        value=dict(schema_version=1,run_id=run_id,session_id=str(uuid4()),state='preparing',drain_state='pending',
            accepted_status=dict(processed_frames=0,accepted_frames=0,rejected_frames=0,journal_pending=None),
            durable=dict(persisted_tracks=0,persisted_passages=0,persisted_turns=0,last_frame_id=None,session_closed=False),
            frame=None,frame_unavailable_reason='awaiting_accepted_frame')
        class Controller:
            failure=None
            def get_processing_frame(self,identity):
                calls.append(identity)
                if self.failure:raise self.failure
                if identity!=run_id:raise PrototypeRunError(404,'run_not_found')
                return deepcopy(value)
            def __getattr__(self,name):
                def forbidden(*args,**kwargs):controls.append(name);raise AssertionError('Read called control boundary')
                return forbidden
        controller=Controller()
        def read(request:Request):
            if request.client.host!='127.0.0.1' or request.headers.get('origin') not in (None,'http://127.0.0.1:18086'):
                raise HTTPException(403,'Origin forbidden')
        def control():controls.append('control');raise AssertionError('GET invoked control dependency')
        app=FastAPI();app.include_router(create_prototype_run_router(controller=controller,require_read=read,require_control=control))
        path=f'/api/prototype/runs/{run_id}/processing-frame'
        with TestClient(app,client=('127.0.0.1',12345)) as client:
            response=client.get(path);self.assertEqual(response.status_code,200);self.assertEqual(response.json(),value)
            self.assertEqual(response.headers['cache-control'],'private, no-store');self.assertEqual(response.headers['x-content-type-options'],'nosniff')
            self.assertEqual(calls,[run_id]);self.assertEqual(controls,[])
            response=client.get(path,headers={'Origin':'https://outside.invalid'})
            self.assertEqual(response.status_code,403);self.assertEqual(calls,[run_id])
            response=client.get('/api/prototype/runs/not-uuid/processing-frame');self.assertEqual(response.status_code,422)
            response=client.get(f'/api/prototype/runs/{uuid4()}/processing-frame');self.assertEqual(response.status_code,404)
            controller.failure=OSError('inert credential/private-path detail')
            response=client.get(path);self.assertEqual(response.status_code,503)
            self.assertEqual(response.json(),{'detail':{'code':'run_storage_unavailable'}})
            self.assertEqual(response.headers['cache-control'],'no-store');self.assertNotIn('credential',response.text)
            self.assertEqual(controls,[])
