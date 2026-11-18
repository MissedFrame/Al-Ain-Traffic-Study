"""Section A recorded tracking; real controller/validators/router, inert I/O peers.

The worker, TrackWriter, PG identity/session and journal boundaries below are
synthetic. No native process, model, SQL, codec, physical camera or browser runs.
Root owns separate native/persistence qualification. Expected PTS/objects are
literal fixtures, not results calculated by the implementation under test.
"""
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from fractions import Fraction
import base64
import hashlib
import io
import json
from pathlib import Path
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
from traffic_api.prototype_run_api import create_prototype_run_router
import traffic_api.prototype_run_controller as controller_module
from traffic_api.prototype_run_controller import (
    InputSpec, RunConfig, WorkerCommand, PrototypeRunController, PrototypeRunError, run_config_sha256,
)
from test_prototype_workflow_api import _contexts


ORIGIN = datetime(2026,11,17,8,tzinfo=timezone.utc)
PTS = (9000, 9040, 9150)  # Native1/1000: actual media offsets .5,.54,.65, not FPS.
BOXES = ([.1,.2,.3,.4], [.2,.25,.4,.45], [.3,.3,.5,.5])
# Complete synthetic1x1 JPEG, used only at byte/producer boundaries.
JPEG = (bytes.fromhex('ffd8ffdb004300')+bytes([1])*64+
    bytes.fromhex('ffc0000b080001000101011100ffc40026')+bytes([0,1]+[0]*15+[0,16,1]+[0]*15+[0])+
    bytes.fromhex('ffda0008010100003f003fffd9'))


def sha(path): return hashlib.sha256(path.read_bytes()).hexdigest()
def write_json(path, value):
    path.write_text(json.dumps(value,sort_keys=True,separators=(',',':'))+'\n',encoding='utf-8')
    return sha(path)


@contextmanager
def recorded_fixture(*,analysis_slot=None):
    with tempfile.TemporaryDirectory(prefix='recorded-tracking-contract-') as temporary:
        root=Path(temporary).resolve();project=root/'verify/project';project.mkdir(parents=True)
        source=root/'synthetic-input.mp4';source.write_bytes(b'TEST_ONLY retained synthetic bytes; not playable')
        model=root/'synthetic-model';model.write_bytes(b'TEST_ONLY model boundary')
        camera=str(uuid4());model_id=str(uuid4());counting,turning=_contexts()
        item=InputSpec('synthetic','Synthetic recorded fixture',source,sha(source),model_id,model,sha(model),ORIGIN,'test',3)
        config=RunConfig(1,camera,counting,turning,run_config_sha256(camera_id=camera,counting_context=counting,turning_context=turning))
        state=SimpleNamespace(sessions={},closed=set(),spawned=0,queries=0,gets=0,provider_calls=0,rows={},
            database_error=False)
        timeline=dict(input_sha256=item.input_sha256,metadata_sha256='d'*64,media_zero_pts=8500,
            time_base_num=1,time_base_den=1000,width=640,height=360,method='retained_stream_start')
        def provider(input_hash):
            state.provider_calls+=1
            if input_hash!=item.input_sha256:raise AssertionError('Timeline requested another source')
            return deepcopy(timeline)
        class Session:
            no_autoflush=nullcontext()
            def __enter__(self):
                if state.database_error:raise SQLAlchemyError('PRIVATE synthetic database error')
                return self
            def __exit__(self,*args):return False
            def execute(self,statement):
                state.queries+=1
                return SimpleNamespace(one=lambda:(str(root/'private-pg/data'),'55437','prototype_demo','prototype_owner'))
            def get(self,entity,identity):
                state.gets+=1
                if entity is ModelVersion:return SimpleNamespace(id=UUID(model_id),weights_sha256=item.model_sha256)
                if entity is AnalysisSession:return state.sessions.get(str(identity))
                raise AssertionError('Unexpected DB entity')
            def scalar(self,statement):return 0
        class Writer:
            def __init__(self,*args,**kwargs):pass
            def prepare_capture(self,*args,**kwargs):pass
            def open(self):pass
            def submit_frame(self,camera_id,sid,frame_id,timestamp,objects,**kwargs):
                state.sessions[str(sid)]=SimpleNamespace(id=sid,camera_id=camera_id,model_version_id=UUID(model_id),
                    last_frame_id=frame_id,ended_at=None,started_at=ORIGIN)
                return True
            def snapshot(self):return {'journal_pending':0}
            def end_session(self,sid,reason):
                state.sessions[str(sid)].ended_at=ORIGIN+timedelta(seconds=1);return True
            def close(self,**kwargs):return {'completed':True}
        class Journal:
            def __enter__(self):return self
            def __exit__(self,*args):return False
            def execute(self,statement):
                if statement.lower()!='select count(*) from track_outbox':raise AssertionError('Unexpected journal statement')
                return SimpleNamespace(fetchone=lambda:(0,))
        validator=AnalysisSupervisor(root/'never-python',root/'never-worker',model,'test://never-opened',root/'logs',
            lambda:False,requested_engine='openvino',requested_device='cpu',cpu_threads=6)
        class Executor:
            def spawn(self,command):
                state.spawned+=1;sid=command.argv[command.argv.index('--session-id')+1]
                ready=dict(type='ready',session_id=sid,model='OTVision YoloFactory/YoloDetector',tracker='CPU motion tracker',
                    runtime_backend='openvino',execution_provider='OpenVINOCPU',device='cpu',requested_device='cpu',fallback_reason=None,
                    runtime_properties=dict(requested_threads=6,effective_threads=6,core_type='PCORE_ONLY',
                        num_streams=1,precision='FP32',inference_requests=1),
                    time_provenance=dict(mode='source_pts',origin=ORIGIN.isoformat(),origin_kind='test',realtime_paced=False,
                        policy='strict_increasing_pts; no timestamp synthesis; recorded is a declaration, not study approval'),
                    speed=dict(status='disabled',test_only=True,field_accepted=False,calibration_id=None))
                anchor=dict(schema_version=1,epoch=f'{sid}:source',anchor_pts=9000,time_base_num=1,time_base_den=1000,
                    anchor_utc='2026-11-17T08:00:00.000000Z',origin_kind='test',mapping_method='declared_offline_first_pts')
                rows=[ready]
                for i,pts in enumerate(PTS,1):
                    rows.append(dict(type='frame',session_id=sid,frame_id=i,
                        timestamp=(ORIGIN+timedelta(milliseconds=pts-9000)).isoformat(),width=640,height=360,
                        inference_ms=1.,inference_fps=1.,image_jpeg_base64=base64.b64encode(JPEG).decode(),
                        tracking=dict(algorithm='motion_v2',min_hits=2,max_lost_seconds=1.5,ended_ids=[]),
                        objects=[dict(track_id=f'{sid}:17',label='car',confidence=.75,box=deepcopy(BOXES[i-1]),confirmed=i>1,
                            observed=i!=2,track_hits=i,first_frame_id=1,first_seen_at=ORIGIN.isoformat())],
                        source_time=dict(epoch=anchor['epoch'],pts=pts,time_base_num=1,time_base_den=1000,observation_anchor=deepcopy(anchor))))
                state.rows[sid]=deepcopy(rows)
                child=SimpleNamespace(stdout=io.StringIO(''.join(json.dumps(r)+'\n' for r in rows)),stderr=io.StringIO(''),returncode=0)
                child.poll=lambda:0
                return child
            def wait(self,child,timeout_seconds):return 0
            def request_stop(self,child):pass
            def kill(self,child):raise AssertionError('Synthetic worker already ended')
        def command(spec):
            receipt=root/'inert-launch.json'
            prefix=(str(project/'.toolchain/python/cpython-3.12-windows-x86_64-none/python.exe'),'-I','-S',
                str(root/'private_bootstrap.py'),'--',str(project/'vision/worker.py'))
            tail=('--input-file',str(source),'--device','cpu','--engine','openvino','--weights',str(model),
                '--session-id',spec.session_id,'--offline-origin','2026-11-17T08:00:00Z','--offline-origin-kind','test',
                '--tracker','motion','--input-size','640','--cpu-threads','6','--cpu-core-type','performance',
                '--opencv-threads','1','--inference-requests','1','--max-frames','3','--pipelined-output')
            return WorkerCommand(prefix+tail,project,dict(PROTOTYPE_ENV='vision',PROTOTYPE_WORKER_LAUNCH_RECEIPT=str(receipt)),receipt)
        def retain(value,run_id,directory):
            (directory/'retained-input.mp4').write_bytes(source.read_bytes())
            manifest=dict(schema_version=1,run_id=run_id,input_id=item.input_id,input_sha256=item.input_sha256,
                bytes=source.stat().st_size,retained_file='retained-input.mp4',mode='retained_input_copy',
                origin='2026-11-17T08:00:00.000000Z',origin_kind='test')
            digest=write_json(directory/'retention-manifest.json',manifest)
            return dict(mode='retained_input_copy',sha256=item.input_sha256,bytes=source.stat().st_size,
                duration_seconds=None,duration_basis='unknown',manifest_sha256=digest)
        kwargs=dict(private_root=root,session_factory=Session,inputs={item.input_id:item},run_config=config,
            command_factory=command,executor=Executor(),frame_validator=validator,retention_adapter=retain,
            tracking_timeline_provider=provider)
        if analysis_slot is not None:kwargs['analysis_slot']=analysis_slot
        with patch('traffic_api.prototype_run_controller.TrackWriter',Writer), \
                patch('traffic_api.prototype_run_controller.sqlite3.connect',return_value=Journal()):
            controller=PrototypeRunController(**kwargs)
            controllers=[controller]
            def start():
                run=controller.start(dict(operation_id=str(uuid4()),input_id=item.input_id,expected_config_sha256=config.config_sha256))
                live=controller._live[run['run_id']];thread=live.thread
                if thread is not None:
                    thread.join(5)
                    if thread.is_alive():raise AssertionError('Synthetic file run did not finish')
                return controller.get_run(run['run_id'])
            def restart(**overrides):
                result=PrototypeRunController(**{**kwargs,**overrides});controllers.append(result);return result
            def raw(run,rows):
                path=root/'runs'/run['run_id']/'worker.ndjson'
                path.write_text(''.join(json.dumps(row)+'\n' for row in rows),encoding='utf-8')
            try:yield SimpleNamespace(controller=controller,state=state,item=item,timeline=timeline,start=start,restart=restart,
                root=root,raw=raw,Session=Session,rows=lambda run:deepcopy(state.rows[run['session_id']]))
            finally:
                for owned in reversed(controllers):
                    if not owned.close(timeout=5)['completed']:raise AssertionError('Synthetic controller did not close')


class RecordedTrackingTests(unittest.TestCase):
    def finished(self,fixture):
        run=fixture.start()
        self.assertEqual((run['state'],run['drain_state'],run['journal_pending']),('completed','drained',0))
        self.assertEqual((run['processed_frames'],run['accepted_frames'],run['rejected_frames']),(3,3,0))
        return run

    def assert_error(self,controller,run,code,status=409):
        with self.assertRaises(PrototypeRunError) as caught:controller.get_tracking_history(run['run_id'])
        self.assertEqual((caught.exception.status_code,caught.exception.code),(status,code))
        self.assertNotIn('PRIVATE',str(caught.exception))

    def test_public_new_file_run_automatically_derives_literal_native_vfr_history_without_mutating_artifacts(self):
        with recorded_fixture() as f:
            run=self.finished(f);directory=f.root/'runs'/run['run_id']
            f.raw(run,[*f.rows(run),dict(type='status',session_id=run['session_id'],protocol={'TEST_ONLY':True})])
            before={p.relative_to(f.root).as_posix():p.read_bytes() for p in f.root.rglob('*') if p.is_file()}
            with patch.object(f.controller._validator,'_validate_frame',side_effect=AssertionError('GET cannot mutate validator')), \
                    patch.object(f.controller._validator,'_validate_runtime',side_effect=AssertionError('GET cannot mutate runtime')):
                value=f.controller.get_tracking_history(run['run_id'])
            expected_frames=[dict(frame_id=i,pts=pts,width=640,height=360,objects=[dict(track_id=f"{run['session_id']}:17",
                label='car',confidence=.75,box=deepcopy(BOXES[i-1]),confirmed=i>1,observed=i!=2)]) for i,pts in enumerate(PTS,1)]
            self.assertEqual(value['frames'],expected_frames)
            self.assertEqual({k:value[k] for k in ('schema_version','run_id','camera_id','session_id','source_epoch',
                'time_base_num','time_base_den','anchor_pts','media_zero_pts','media_mapping_basis','admission_basis')},
                dict(schema_version=1,run_id=run['run_id'],camera_id=run['camera_id'],session_id=run['session_id'],
                    source_epoch=f"{run['session_id']}:source",time_base_num=1,time_base_den=1000,anchor_pts=9000,
                    media_zero_pts=8500,media_mapping_basis='hash_bound_retained_stream_origin',
                    admission_basis='terminal_zero_rejections_per_record_reconciliation'))
            self.assertEqual([Fraction(row['pts']-value['media_zero_pts'],1000) for row in value['frames']],
                [Fraction(1,2),Fraction(27,50),Fraction(13,20)])
            self.assertEqual(value['raw_log_sha256'],sha(directory/'worker.ndjson'))
            self.assertEqual(value['final_status_sha256'],sha(directory/'status.json'))
            self.assertEqual(value['run_manifest_sha256'],run['run_manifest_sha256'])
            self.assertEqual(value['input_sha256'],f.item.input_sha256)
            self.assertEqual(value['retained_sha256'],f.item.input_sha256)
            self.assertEqual(value['metadata_sha256'],'d'*64)
            self.assertNotIn('image_jpeg_base64',json.dumps(value));self.assertNotIn('first_seen_at',json.dumps(value))
            self.assertEqual({p.relative_to(f.root).as_posix():p.read_bytes() for p in f.root.rglob('*') if p.is_file()},before)
            self.assertEqual(f.state.spawned,1)

    def test_single_cached_fingerprint_is_read_once_returned_by_copy_evicted_and_rebuilt_after_restart(self):
        with recorded_fixture() as f:
            a=self.finished(f);b=self.finished(f);reads=[];original=Path.open
            def opened(path,*args,**kwargs):
                if path.name=='worker.ndjson':reads.append(path.parent.name)
                return original(path,*args,**kwargs)
            with patch.object(Path,'open',opened):
                first=f.controller.get_tracking_history(a['run_id'])
                first['frames'][0]['objects'][0]['box'][0]=.9
                again=f.controller.get_tracking_history(a['run_id'])
                self.assertEqual(again['frames'][0]['objects'][0]['box'],[.1,.2,.3,.4])
                self.assertEqual(reads,[a['run_id']])
                f.controller.get_tracking_history(b['run_id'])
                f.controller.get_tracking_history(a['run_id'])
                self.assertEqual(reads,[a['run_id'],b['run_id'],a['run_id']])
                restarted=f.restart()
                rebuilt=restarted.get_tracking_history(a['run_id'])
                self.assertEqual(rebuilt,again)
                self.assertEqual(reads,[a['run_id'],b['run_id'],a['run_id'],a['run_id']])
            self.assertEqual(f.state.spawned,2,'GET/restart must not launch another worker')

    def test_equal_aggregate_count_and_watermark_do_not_admit_wrong_per_record_membership(self):
        mutations=[
            lambda rows:rows[3].update(frame_id=2),
            lambda rows:rows[2].update(session_id=str(uuid4())),
            lambda rows:rows.__setitem__(slice(1,3),[rows[2],rows[1]]),
            lambda rows:rows[2].update(type='status'),
            lambda rows:rows.insert(0,deepcopy(rows[0])),
        ]
        with recorded_fixture() as f:
            run=self.finished(f)
            for mutate in mutations:
                with self.subTest(mutation=mutate):
                    rows=f.rows(run);mutate(rows);f.raw(run,rows)
                    self.assert_error(f.controller,run,'tracking_history_integrity_conflict')
            f.raw(run,f.rows(run))
            self.assertEqual(len(f.controller.get_tracking_history(run['run_id'])['frames']),3)

    def test_ready_runtime_model_provenance_and_allowlisted_status_are_verified(self):
        with recorded_fixture() as f:
            run=self.finished(f);directory=f.root/'runs'/run['run_id']
            for change in ({'session_id':str(uuid4())},{'execution_provider':'CUDAExecutionProvider'},
                    {'model':'fabricated detector'},{'tracker':'unknown'},
                    {'time_provenance':{'mode':'wall_clock'}}):
                rows=f.rows(run);rows[0].update(change)
                # Even an internally matching ready file is insufficient.
                write_json(directory/'worker-ready.json',rows[0]);f.raw(run,rows)
                self.assert_error(f.controller,run,'tracking_history_integrity_conflict')
            rows=f.rows(run);write_json(directory/'worker-ready.json',rows[0])
            for message in ({'type':'error','session_id':run['session_id']},
                    {'type':'invented','session_id':run['session_id']},
                    {'type':'status','session_id':str(uuid4())}):
                f.raw(run,[*rows,message]);self.assert_error(f.controller,run,'tracking_history_integrity_conflict')

    def test_epoch_base_anchor_pts_utc_and_object_semantics_are_not_silently_repaired(self):
        def clock(rows,key,value):rows[2]['source_time'][key]=value
        mutations=[
            lambda r:clock(r,'epoch','foreign'), lambda r:clock(r,'pts',9000),
            lambda r:clock(r,'time_base_num',2), lambda r:clock(r,'time_base_den',2000),
            lambda r:r[2]['source_time']['observation_anchor'].update(anchor_pts=8999),
            lambda r:r[2].update(timestamp='2026-11-17T08:00:02Z'),
            lambda r:r[2]['objects'][0].update(box=[.4,.2,.1,.3]),
            lambda r:r[2]['objects'][0].update(confirmed=False),
            lambda r:r[2]['objects'][0].update(track_id=f'{uuid4()}:17'),
            lambda r:r[2]['objects'].append(deepcopy(r[2]['objects'][0])),
            lambda r:r[2]['objects'][0].update(confidence=float('nan')),
        ]
        with recorded_fixture() as f:
            run=self.finished(f)
            for mutate in mutations:
                rows=f.rows(run);mutate(rows);f.raw(run,rows)
                self.assert_error(f.controller,run,'tracking_history_integrity_conflict')
            # Positive controls establish complete admissible histories first.
            # Fraction(True)/Fraction(1) equal1, so a1/1 clock catches type-only
            # acceptance bugs rather than merely unequal-rational rejection.
            status_path=f.root/'runs'/run['run_id']/'status.json'
            original_status=json.loads(status_path.read_bytes())
            variants=[(1,'1/1',[
                '2026-11-17T08:00:00.000000Z','2026-11-17T08:00:40.000000Z','2026-11-17T08:02:30.000000Z'],
                [True,1]),
                (24000,'1/24000',[
                '2026-11-17T08:00:00.000000Z','2026-11-17T08:00:00.001667Z','2026-11-17T08:00:00.006250Z'],
                ['0'*65+'1/24000'])]
            for denominator,valid_base,stamps,bad_bases in variants:
                f.timeline['time_base_den']=denominator
                write_json(status_path,{**original_status,'time_base_den':denominator,'observed_end':stamps[-1]})
                rows=f.rows(run)
                for row,stamp in zip(rows[1:],stamps):
                    row['timestamp']=stamp
                    row['source_time'].update(time_base_den=denominator,time_base=valid_base)
                    row['source_time']['observation_anchor']['time_base_den']=denominator
                f.raw(run,rows)
                admitted=f.restart().get_tracking_history(run['run_id'])
                self.assertEqual((admitted['time_base_num'],admitted['time_base_den']),(1,denominator))
                self.assertEqual([frame['pts'] for frame in admitted['frames']],[9000,9040,9150])
                for bad_base in bad_bases:
                    with self.subTest(optional_time_base=bad_base):
                        bad_rows=deepcopy(rows);bad_rows[2]['source_time']['time_base']=bad_base;f.raw(run,bad_rows)
                        self.assert_error(f.restart(),run,'tracking_history_integrity_conflict')

    def test_unavailable_timeline_zero_rejections_closed_session_and_exact_watermark_are_required(self):
        with recorded_fixture() as f:
            run=self.finished(f);directory=f.root/'runs'/run['run_id'];status=json.loads((directory/'status.json').read_bytes())
            self.assert_error(f.restart(tracking_timeline_provider=None),run,'tracking_history_unavailable')
            original_timeline=deepcopy(f.timeline)
            for change in ({'input_sha256':'0'*64},{'method':'assumed_fps'},{'time_base_num':2,'time_base_den':2000},
                    {'width':360,'height':640},{'metadata_sha256':'not-a-hash'}):
                f.timeline.clear();f.timeline.update({**original_timeline,**change})
                self.assert_error(f.restart(),run,'tracking_history_integrity_conflict')
            f.timeline.clear();f.timeline.update(original_timeline)
            for change in ({'rejected_frames':1},{'accepted_frames':2},{'processed_frames':4}):
                write_json(directory/'status.json',{**status,**change})
                self.assert_error(f.restart(),run,'tracking_history_unavailable')
            write_json(directory/'status.json',status)
            session=f.state.sessions[run['session_id']];session.ended_at=None
            self.assert_error(f.restart(),run,'tracking_history_unavailable')
            session.ended_at=ORIGIN;session.last_frame_id=2
            self.assert_error(f.restart(),run,'tracking_history_unavailable')
            session.last_frame_id=3
            self.assertEqual(len(f.restart().get_tracking_history(run['run_id'])['frames']),3)
            for key in ('camera_id','model_version_id'):
                original=getattr(session,key);setattr(session,key,uuid4())
                self.assert_error(f.restart(),run,'tracking_history_unavailable');setattr(session,key,original)
            session.started_at=ORIGIN+timedelta(seconds=1)
            self.assert_error(f.restart(),run,'tracking_history_integrity_conflict');session.started_at=ORIGIN
            original_get=f.Session.get
            def bad_model(db,entity,identity):
                result=original_get(db,entity,identity)
                return SimpleNamespace(weights_sha256='0'*64) if entity is ModelVersion else result
            with patch.object(f.Session,'get',bad_model):
                self.assert_error(f.restart(),run,'tracking_history_integrity_conflict')

    def test_limits_reject_instead_of_truncating_and_invalid_json_never_becomes_empty_success(self):
        with recorded_fixture() as f:
            run=self.finished(f);path=f.root/'runs'/run['run_id']/'worker.ndjson'
            self.assertEqual((controller_module.TRACKING_LOG_BYTES,controller_module.TRACKING_LINE_BYTES,
                controller_module.TRACKING_FRAME_CAP,controller_module.TRACKING_OBJECT_CAP,controller_module.TRACKING_INDEX_BYTES),
                (128*1024*1024,2*1024*1024,512,300,4*1024*1024))
            for suffix in (b'{"type":"frame"',b'{"type":"status","type":"ready"}\n',b'[]\n'):
                f.raw(run,f.rows(run))
                with path.open('ab') as stream:stream.write(suffix)
                self.assert_error(f.controller,run,'tracking_history_integrity_conflict')
            f.raw(run,f.rows(run))
            with path.open('ab') as stream:stream.write(b'X'*(2*1024*1024+1)+b'\n')
            self.assert_error(f.controller,run,'tracking_history_too_large',413)
            rows=f.rows(run);rows[1]['objects']*=301;f.raw(run,rows)
            self.assert_error(f.controller,run,'tracking_history_too_large',413)
            f.raw(run,f.rows(run))
            with patch('traffic_api.prototype_run_controller.TRACKING_LOG_BYTES',8):
                self.assert_error(f.restart(),run,'tracking_history_too_large',413)
            # Exercise serialization bound without manufacturing a giant history.
            with patch('traffic_api.prototype_run_controller.TRACKING_INDEX_BYTES',32):
                self.assert_error(f.restart(),run,'tracking_history_too_large',413)
            status_path=path.parent/'status.json';status=json.loads(status_path.read_bytes())
            write_json(status_path,{**status,'processed_frames':513,'accepted_frames':513})
            self.assert_error(f.restart(),run,'tracking_history_too_large',413)

    def test_cached_source_change_is_revalidated_and_io_failures_are_sanitized(self):
        with recorded_fixture() as f:
            run=self.finished(f);f.controller.get_tracking_history(run['run_id'])
            rows=f.rows(run);rows[3]['objects'][0]['box']=[.4,.4,.6,.6];f.raw(run,rows)
            value=f.controller.get_tracking_history(run['run_id'])
            self.assertEqual(value['frames'][2]['objects'][0]['box'],[.4,.4,.6,.6])
            self.assertEqual(value['raw_log_sha256'],sha(f.root/'runs'/run['run_id']/'worker.ndjson'))
            original=Path.open
            def inaccessible(path,*args,**kwargs):
                if path.name=='worker.ndjson':raise OSError('PRIVATE synthetic source path')
                return original(path,*args,**kwargs)
            with patch.object(Path,'open',inaccessible):
                self.assert_error(f.restart(),run,'run_storage_unavailable',503)


class RecordedTrackingRouteTests(unittest.TestCase):
    def test_actual_get_route_guards_uuid_no_writes_and_private_error_headers(self):
        identity=str(uuid4());calls=[];denied=[False]
        class Controller:
            error=None
            def get_tracking_history(self,run_id):
                calls.append(run_id)
                if self.error:raise self.error
                return {'TEST_ONLY':'route boundary; domain tested separately','run_id':run_id}
            def __getattr__(self,name):raise AssertionError('Read route called another controller operation: '+name)
        controller=Controller()
        def read(request:Request):
            if denied[0] or request.headers.get('origin') not in (None,'http://127.0.0.1:18086'):
                raise HTTPException(403,'Forbidden')
        def control():raise AssertionError('Tracking history is read-only')
        app=FastAPI();app.include_router(create_prototype_run_router(controller=controller,require_read=read,require_control=control))
        route=f'/api/prototype/runs/{identity}/tracking-history'
        with TestClient(app,client=('127.0.0.1',12345)) as client:
            response=client.get(route);self.assertEqual(response.status_code,200)
            self.assertEqual(response.json()['run_id'],identity);self.assertEqual(calls,[identity])
            for error,status,code in ((PrototypeRunError(409,'tracking_history_unavailable'),409,'tracking_history_unavailable'),
                    (PrototypeRunError(413,'tracking_history_too_large'),413,'tracking_history_too_large'),
                    (SQLAlchemyError('PRIVATE database details'),503,'run_storage_unavailable'),
                    (OSError('PRIVATE source path'),503,'run_storage_unavailable')):
                controller.error=error;response=client.get(route)
                self.assertEqual(response.status_code,status);self.assertEqual(response.json(),{'detail':{'code':code}})
                self.assertEqual(response.headers['cache-control'],'private, no-store')
                self.assertEqual(response.headers['x-content-type-options'],'nosniff');self.assertNotIn('PRIVATE',response.text)
            self.assertEqual(client.get('/api/prototype/runs/not-uuid/tracking-history').status_code,422)
            before=len(calls);self.assertEqual(client.get(route,headers={'Origin':'https://outside.invalid'}).status_code,403)
            self.assertEqual(len(calls),before)


class SharedFileLiveAdmissionTests(unittest.TestCase):
    """B2 integration over actual public file admission; same inert fixture."""
    def test_live_ownership_blocks_file_start_without_spawning_and_release_allows_real_file_path(self):
        from traffic_api.live_frame_protocol import AnalysisSlot, AnalysisBusy
        slot=AnalysisSlot();owner=str(uuid4());slot.acquire('live',owner)
        with recorded_fixture(analysis_slot=slot) as f:
            with self.assertRaises((PrototypeRunError,AnalysisBusy)) as caught:f.start()
            self.assertEqual((caught.exception.status_code,caught.exception.code),(409,'analysis_busy'))
            self.assertEqual(f.state.spawned,0)
            self.assertEqual(slot.snapshot(),(('live',owner,False),))
            slot.release('live',owner,drained=True,child_exited=True)
            final=f.start()
            self.assertEqual((final['state'],final['drain_state']),('completed','drained'))
            self.assertEqual(f.state.spawned,1)
            self.assertEqual(slot.snapshot(),())

    def test_reading_closed_recording_history_remains_available_while_live_owns_slot(self):
        from traffic_api.live_frame_protocol import AnalysisSlot
        slot=AnalysisSlot()
        with recorded_fixture(analysis_slot=slot) as f:
            final=f.start();self.assertEqual(final['state'],'completed')
            owner=str(uuid4());slot.acquire('live',owner)
            try:
                result=f.controller.get_tracking_history(final['run_id'])
                self.assertEqual([row['frame_id'] for row in result['frames']],[1,2,3])
                self.assertEqual(slot.snapshot(),(('live',owner,False),))
                self.assertEqual(f.state.spawned,1)
            finally:slot.release('live',owner,drained=True,child_exited=True)


class RecordedAtomicEvidenceTests(unittest.TestCase):
    def test_atomic_publication_is_admitted_but_same_size_mtime_restored_raw_tamper_is_revalidated(self):
        import os
        with recorded_fixture() as f:
            run=f.start();self.assertEqual(run['state'],'completed')
            directory=f.root/'runs'/run['run_id'];raw=directory/'worker.ndjson';ready=directory/'worker-ready.json'
            raw_bytes=raw.read_bytes();ready_bytes=ready.read_bytes();raw_stat=raw.stat();ready_stat=ready.stat()
            reads=[];original_open=Path.open
            def opened(path,*args,**kwargs):
                if path==raw:reads.append(path)
                return original_open(path,*args,**kwargs)
            with patch.object(Path,'open',opened):
                before=f.controller.get_tracking_history(run['run_id'])
                self.assertEqual(len(reads),1)
                replacement=directory/'.ready-atomic-test'
                replacement.write_bytes(ready_bytes)
                os.utime(replacement,ns=(ready_stat.st_atime_ns,ready_stat.st_mtime_ns));os.replace(replacement,ready)
                after=f.controller.get_tracking_history(run['run_id'])
                self.assertEqual(after,before)
                self.assertEqual(len(reads),2,'Changed publication identity invalidates the one-index fingerprint')
                tampered=raw_bytes.replace(b'"frame_id": 2',b'"frame_id": 1',1)
                self.assertNotEqual(tampered,raw_bytes);self.assertEqual(len(tampered),len(raw_bytes))
                replacement=directory/'.raw-atomic-test';replacement.write_bytes(tampered)
                os.utime(replacement,ns=(raw_stat.st_atime_ns,raw_stat.st_mtime_ns));os.replace(replacement,raw)
                self.assertEqual(raw.stat().st_mtime_ns,raw_stat.st_mtime_ns)
                with self.assertRaises(PrototypeRunError) as caught:f.controller.get_tracking_history(run['run_id'])
                self.assertEqual((caught.exception.status_code,caught.exception.code),(409,'tracking_history_integrity_conflict'))
                self.assertEqual(len(reads),3,'Restored mtime must not return cached accepted annotations')
