"""Prototype consumer contracts. Synthetic worker/ingress boundaries are explicit.

The early clock regression runs the real controller and real frame validators;
it does not qualify PostgreSQL persistence, native worker execution or physical UTC.
"""
import base64
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from traffic_api.analysis import AnalysisSupervisor
from traffic_api.live_frame_protocol import AnalysisSlot
from traffic_api.models import AnalysisSession, ModelVersion
from traffic_api.passage_engine import config_sha256 as passage_hash
from traffic_api.turning_engine import config_sha256 as turning_hash
from traffic_api.prototype_run_controller import (
    InputSpec, RunConfig, WorkerCommand, PrototypeRunController, run_config_sha256,
)


def _contexts():
    gate = dict(algorithm='line_crossing_v1', anchor='bottom_center', start=[.2,.5],
        end=[.8,.5], deadband=.01, stable_observations=2, max_gap_seconds=.5,
        timezone_name='Asia/Dubai', positive_label='Inbound', negative_label='Outbound',
        eligible_labels=['car','motorcycle','bus','truck'], repeat_policy='every_stable_crossing')
    turning = dict(version=1, algorithm='ordered_approaches_v1', anchor='bottom_center',
        timezone_name='Asia/Dubai', deadband=.01, stable_observations=2,
        max_gap_seconds=.5, max_traversal_seconds=120.,
        eligible_labels=['car','motorcycle','bus','truck'], repeat_policy='every_ordered_pair',
        aggregation_time='entry', approaches=[
            dict(key='north',label='North',start=[.35,.2],end=[.65,.2],enter_direction='negative_to_positive'),
            dict(key='south',label='South',start=[.35,.8],end=[.65,.8],enter_direction='positive_to_negative')],
        routes=[dict(from_approach='north',to_approach='south',turn='through')],
        peak_periods=dict(am=dict(start='07:00',end='09:00'),pm=dict(start='16:00',end='19:00')),
        peak_step_minutes=15)
    return (dict(version=1,lines=[dict(id=str(uuid4()),config=gate,config_sha256=passage_hash(gate))]),
        dict(version=1,configuration_id=str(uuid4()),config=turning,config_sha256=turning_hash(turning)))


class PrototypeControllerClockTests(unittest.TestCase):
    def test_shifted_timestamp_is_rejected_before_ingress_after_valid_native_frame(self):
        """PTS+anchor says 08:00:01; an independently valid 08:15:01 must not enter."""
        with tempfile.TemporaryDirectory(prefix='prototype-clock-contract-') as temporary:
            root = Path(temporary).resolve()
            project = root/'verify/project'; project.mkdir(parents=True)
            source = root/'synthetic.input'; source.write_bytes(b'TEST_ONLY finite input boundary')
            model = root/'synthetic.model'; model.write_bytes(b'TEST_ONLY no inference model')
            digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
            origin = datetime(2026,11,9,8,tzinfo=timezone.utc)
            item = InputSpec('clock-fixture','Synthetic clock fixture',source,digest(source),
                str(uuid4()),model,digest(model),origin,'test',2)
            counting, turning = _contexts()
            camera = str(uuid4())
            config = RunConfig(1,camera,counting,turning,run_config_sha256(
                camera_id=camera,counting_context=counting,turning_context=turning))
            ingress = []
            real_connect = sqlite3.connect
            @contextmanager
            def closed_journal(*args,**kwargs):
                # sqlite3.Connection's context manager does not close its file.
                # Preserve transaction behavior and release each test-owned handle
                # in its creating thread, before temporary-directory cleanup.
                connection=real_connect(*args,**kwargs)
                try:
                    with connection: yield connection
                finally: connection.close()
            validator = AnalysisSupervisor(root/'never-executed-python',root/'never-executed-worker',
                model,'test://never-opened',root/'validator-logs',lambda: False,
                requested_engine='openvino',requested_device='cpu',cpu_threads=6)

            # These are genuine external boundaries, not replacements for clock checks.
            class IdentitySession:
                def __enter__(self): return self
                def __exit__(self,*args): return False
                def execute(self,statement):
                    return SimpleNamespace(one=lambda: (str(root/'private-pg/data'),'55437','prototype_demo','prototype_owner'))
                def get(self,entity,identity):
                    if entity is ModelVersion: return SimpleNamespace(weights_sha256=item.model_sha256)
                    if entity is AnalysisSession:
                        return SimpleNamespace(last_frame_id=ingress[-1][0] if ingress else None,ended_at=origin)
                    raise AssertionError('Unexpected identity-boundary entity')
                def scalar(self,statement): return 0

            class IngressSpy:
                def __init__(self,url,journal,**kwargs):
                    self.journal=journal
                    with sqlite3.connect(journal) as db: db.execute('CREATE TABLE track_outbox(id INTEGER)')
                def prepare_capture(self,*args,**kwargs): pass
                def open(self): pass
                def submit_frame(self,camera,sid,frame_id,timestamp,objects,**kwargs):
                    ingress.append((frame_id,timestamp,deepcopy(kwargs))); return True
                def snapshot(self): return dict(journal_pending=0)
                def end_session(self,*args): return True
                def close(self,**kwargs): return dict(completed=True)

            commands=[]
            def command(spec):
                commands.append(spec)
                receipt=root/'synthetic-launch.json'
                prefix=(str(project/'.toolchain/python/cpython-3.12-windows-x86_64-none/python.exe'),
                    '-I','-S',str(root/'private_bootstrap.py'),'--',str(project/'vision/worker.py'))
                flags=('--input-file',str(source),'--device','cpu','--engine','openvino',
                    '--weights',str(model),'--session-id',spec.session_id,'--offline-origin',origin.isoformat(),
                    '--offline-origin-kind','test','--tracker','motion','--input-size','640',
                    '--cpu-threads','6','--cpu-core-type','performance','--opencv-threads','1',
                    '--inference-requests','1','--max-frames','2','--pipelined-output')
                return WorkerCommand(prefix+flags,project,dict(PROTOTYPE_ENV='vision',
                    PROTOTYPE_WORKER_LAUNCH_RECEIPT=str(receipt)),receipt)

            frames=[]
            class Executor:
                def spawn(self,command):
                    sid=commands[-1].session_id
                    anchor=dict(schema_version=1,epoch='synthetic-clock-epoch',anchor_pts=900000,
                        time_base_num=1,time_base_den=90000,anchor_utc='2026-11-09T08:00:00.000000Z',
                        origin_kind='test',mapping_method='declared_offline_first_pts')
                    ready=dict(type='ready',session_id=sid,runtime_backend='openvino',
                        execution_provider='OpenVINOCPU',device='cpu',requested_device='cpu',fallback_reason=None)
                    for number,pts,stamp in ((1,900000,'2026-11-09T08:00:00.000000Z'),
                            (2,990000,'2026-11-09T08:15:01.000000Z')):
                        row=dict(type='frame',session_id=sid,frame_id=number,timestamp=stamp,
                            width=64,height=64,inference_ms=1.,inference_fps=1.,objects=[],
                            image_jpeg_base64=base64.b64encode(b'\xff\xd8TEST_ONLY\xff\xd9').decode('ascii'),
                            source_time=dict(epoch=anchor['epoch'],pts=pts,time_base_num=1,
                                time_base_den=90000,observation_anchor=deepcopy(anchor)))
                        # Prove the inconsistent frame is otherwise valid input to the real validator.
                        if validator._validate_frame(row,sid) is None:
                            raise AssertionError('Synthetic clock witness failed genuine frame validation')
                        frames.append(row)
                    child=SimpleNamespace(stdout=io.StringIO(''.join(json.dumps(row)+'\n' for row in [ready,*frames])),
                        stderr=io.StringIO(''),poll=lambda: 0)
                    return child
                def request_stop(self,child): pass
                def wait(self,child,timeout_seconds): return 0
                def kill(self,child): raise AssertionError('Finite fake worker must not need killing')

            def retain(value,run_id,directory):
                return dict(mode='retained_input_copy',sha256=item.input_sha256,bytes=source.stat().st_size,
                    duration_seconds=None,duration_basis='unknown',manifest_sha256='a'*64)

            with patch('traffic_api.prototype_run_controller.TrackWriter',IngressSpy), \
                    patch('traffic_api.prototype_run_controller.sqlite3.connect',side_effect=closed_journal):
                controller=PrototypeRunController(private_root=root,session_factory=IdentitySession,
                    inputs={item.input_id:item},run_config=config,command_factory=command,
                    executor=Executor(),frame_validator=validator,retention_adapter=retain)
                try:
                    admitted=controller.start(dict(operation_id=str(uuid4()),input_id=item.input_id,
                        expected_config_sha256=config.config_sha256))
                    # Join is only deterministic test synchronization; assertions use public/durable receipts.
                    thread=controller._live[admitted['run_id']].thread
                    thread.join(10)
                    self.assertFalse(thread.is_alive(),'Finite synthetic run failed to finish')
                    self.assertEqual(len(frames),2,'Both witnesses must reach genuine frame validation')
                    self.assertEqual([row[0] for row in ingress],[1],
                        'Shifted frame crossed the persistence boundary despite its PTS/anchor')
                    final=controller.get_run(admitted['run_id'])
                    self.assertEqual((final['state'],final['accepted_frames'],final['rejected_frames']),('failed',1,1))
                    self.assertEqual(final['error_code'],'prototype_file_clock_mismatch')
                    stored=json.loads((root/'runs'/admitted['run_id']/'status.json').read_text('utf-8'))
                    self.assertEqual(stored,final)
                    self.assertEqual(final['observed_end'],'2026-11-09T08:00:00.000000Z')
                    self.assertTrue(final['test_only']); self.assertFalse(final['field_accepted'])
                finally:
                    self.assertTrue(controller.close(timeout=10)['completed'])

# Preparation fragment only: not imported/discovered/executed. Merge after ROOT clock lease clears.
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
import asyncio
import os
from threading import Barrier, Lock
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker
from traffic_api.models import (Site, Camera, VehicleClass, VehicleTrack, CountingLine,
    TurningConfiguration, TurningSession, PassageEvent, TurningEvent, OperatorReview)
from traffic_api.operator_reviews import ReviewScope, assign_review, get_review_history
from traffic_api.prototype_run_controller import PrototypeRunError
from traffic_api.prototype_app import create_prototype_app
from traffic_api.study_snapshot import snapshot_events
from study_tools.contracts import digest
from study_tools.spool import SpoolReader, SnapshotIntegrityError
from study_tools.acceptance import evaluate_study
from study_tools.reporting import build_package
from study_tools.tests.test_prototype_workflow_reports import prototype_fixture, read_csv


class PrototypeWorkflowPostgresTests(unittest.TestCase):
    """Native1b retained PG rows; no normal app, create_all, worker, or row cleanup.

    The injected controller here supplies trusted run bindings/scopes only. Actual
    snapshot queries, review service/router, ContextVar adapter and exports run.
    """
    @classmethod
    def setUpClass(cls):
        url=os.environ.get('TEST_DATABASE_URL')
        if not url: raise RuntimeError('Explicit ROOT-owned native1b private TEST_DATABASE_URL required')
        parsed=urlsplit(url)
        if not parsed.scheme.startswith('postgresql') or parsed.hostname!='127.0.0.1' or parsed.port!=55437:
            raise RuntimeError('Prototype workflow tests require ROOT private loopback55437')
        cls.engine=create_engine(url)
        cls.sessions=sessionmaker(bind=cls.engine,expire_on_commit=False)
        try:
            with cls.sessions() as db:
                if db.execute(text('SELECT version_num FROM alembic_version')).scalar_one()!='1b0d83ef5c72':
                    raise AssertionError('Native1b migration required; metadata creation is insufficient')
                if db.execute(text('SELECT current_database(),current_user,inet_server_port()')).one()!=(
                        'prototype_demo','prototype_owner',55437):
                    raise AssertionError('Actual private PG identity mismatch')
                if (parsed.path.lstrip('/'),parsed.username)!=('prototype_demo','prototype_owner'):
                    raise AssertionError('Explicit URL disagrees with owned database identity')
        except Exception:
            cls.engine.dispose();raise

    @classmethod
    def tearDownClass(cls): cls.engine.dispose()

    def setUp(self):
        self.temporary=tempfile.TemporaryDirectory(prefix='prototype-native-contract-')
        self.addCleanup(self.temporary.cleanup)
        self.root=Path(self.temporary.name).resolve()
        self.project=self.root/'project';self.project.mkdir()
        self.build=self.root/'dist';self.build.mkdir();(self.build/'index.html').write_text('<!doctype html><title>TEST_ONLY</title>',encoding='utf-8')
        namespace=uuid4().hex
        self.t0=datetime(2026,11,9,8,tzinfo=timezone.utc)
        self.counting,self.turning=_contexts()
        with self.sessions() as db:
            site=Site(name='Prototype native fixture '+namespace,timezone_name='Asia/Dubai')
            model=ModelVersion(version='prototype-fixture-'+namespace,weights_ref='test://no-model-execution',
                weights_sha256='d'*64,license_id='synthetic-only',settings={})
            generic=VehicleClass(code='P'+namespace[:22],label='Prototype generic '+namespace)
            db.add_all([site,model,generic]);db.flush()
            cameras=[Camera(site_id=site.id,name='Fixture camera '+str(index),
                media_path='prototype-no-camera-'+uuid4().hex,is_active=False) for index in range(2)]
            db.add_all(cameras);db.flush()
            sessions=[AnalysisSession(camera_id=camera.id,model_version_id=model.id,started_at=self.t0,
                ended_at=self.t0+timedelta(seconds=10),last_frame_id=12,end_reason='synthetic_contract_fixture') for camera in cameras]
            db.add_all(sessions);db.flush()
            tracks=[]
            for camera,session in zip(cameras,sessions):
                own=[VehicleTrack(camera_id=camera.id,session_id=session.id,source_track_id=number,
                    model_version_id=model.id,vehicle_class_code=generic.code,observed_label='car',confidence=.75,
                    started_at=self.t0,last_seen_at=self.t0+timedelta(seconds=4)) for number in (1,2,3)]
                db.add_all(own);tracks.append(own)
            db.flush()
            line_config=self.counting['lines'][0]['config']
            line=CountingLine(camera_id=cameras[0].id,name='Native fixture line',version=1,enabled=True,
                config=line_config,config_sha256=passage_hash(line_config))
            turning_config=TurningConfiguration(camera_id=cameras[0].id,name='Native fixture turns',version=1,
                config=self.turning['config'],config_sha256=self.turning['config_sha256'],enabled=True)
            db.add_all([line,turning_config]);db.flush()
            db.add(TurningSession(session_id=sessions[0].id,camera_id=cameras[0].id,
                configuration_id=turning_config.id,config=turning_config.config,
                config_sha256=turning_config.config_sha256,timezone_name='Asia/Dubai'));db.flush()
            passages=[]
            for index,(track_index,crossing) in enumerate(((0,1),(0,2),(1,1),(2,1)),1):
                track=tracks[0][track_index]
                event=PassageEvent(camera_id=cameras[0].id,session_id=sessions[0].id,line_id=line.id,
                    track_id=track.id,source_track_id=track.source_track_id,crossing_index=crossing,
                    direction='negative_to_positive',crossed_at=self.t0+timedelta(seconds=index),
                    frame_before=index*2-1,frame_after=index*2,observed_label='car',context_sha256='e'*64)
                db.add(event);passages.append(event)
            turn=TurningEvent(camera_id=cameras[0].id,session_id=sessions[0].id,configuration_id=turning_config.id,
                track_id=tracks[0][0].id,source_track_id=1,occurrence_index=1,from_approach='north',to_approach='south',
                turn='through',observed_label='car',entered_at=self.t0+timedelta(seconds=1),
                exited_at=self.t0+timedelta(seconds=3),entry_frame_before=1,entry_frame_after=2,
                exit_frame_before=3,exit_frame_after=4,config_sha256=turning_config.config_sha256)
            db.add(turn);db.flush()
            self.cameras=[item.id for item in cameras];self.sids=[item.id for item in sessions]
            self.tracks=[[item.id for item in own] for own in tracks]
            self.model=model.id;self.passage_ids=[str(item.id) for item in passages]
            self.turn_id=str(turn.id)
            db.commit()
        self.scopes=[ReviewScope(frozenset({camera}),frozenset({sid})) for camera,sid in zip(self.cameras,self.sids)]
        self.study,self.binding,_=prototype_fixture(saved=False)
        self.study['study_id']=str(uuid4())
        self.study['source_selection']=dict(camera_ids=[str(self.cameras[0])],
            start='2026-11-09T08:00:00Z',end='2026-11-09T09:00:00Z')
        self.binding.update(run_id=str(uuid4()),camera_id=str(self.cameras[0]),session_id=str(self.sids[0]),
            model_id=str(self.model),persisted_passages=4,persisted_turns=1,
            observed_start='2026-11-09T08:00:01Z',observed_end='2026-11-09T08:00:04Z')
        self.study['prototype_profile'].update(run_id=self.binding['run_id'],expected_review_selection_sha256=None)
        self.other_run=str(uuid4())

    def request(self,track,classification,expected=0):
        with self.sessions() as db: target=get_review_history(db,track,self.scopes[0])['target']
        return dict(schema_version=1,operation_id=str(uuid4()),expected_revision=expected,
            target_identity_sha256=target['target_identity_sha256'],study_class=classification,
            actor='Automated prototype walkthrough',entry_origin='automated_walkthrough',
            reason='Automated synthetic fixture, not human validation')

    def commit_review(self,track,classification,expected=0):
        request=self.request(track,classification,expected)
        with self.sessions() as db:
            result=assign_review(db,track,request,self.scopes[0]);db.commit()
        return result

    def snapshot(self,study=None):
        return snapshot_events(study or self.study,self.sessions,project_root=self.project,prototype_run=deepcopy(self.binding))

    def controller_boundary(self,barrier=None):
        test=self
        class ControllerBoundary:
            private_root=test.root
            def review_scope(self,run_id):
                if run_id==test.binding['run_id']: return test.scopes[0]
                if run_id==test.other_run: return test.scopes[1]
                raise PrototypeRunError(404,'run_not_found')
            def resolve_run(self,run_id,manifest_sha256):
                if run_id!=test.binding['run_id']: raise PrototypeRunError(404,'run_not_found')
                if manifest_sha256!=test.binding['run_manifest_sha256']:
                    raise PrototypeRunError(409,'run_manifest_conflict')
                return deepcopy(test.binding)
            def close(self,timeout=30): return dict(completed=True,runs=[])
        return ControllerBoundary()

    def test_native_snapshot5_latest_heads_conserve_occurrences_and_old_export(self):
        self.commit_review(self.tracks[0][0],'LV')
        self.commit_review(self.tracks[0][1],None)
        old_snapshot=self.snapshot()
        self.assertEqual(old_snapshot['schema_version'],5)
        self.assertEqual(old_snapshot['counts'],dict(events=4,turning_events=1,assessments=0,operator_reviews=2,review_selections=3))
        reader=SpoolReader(self.project,self.study,old_snapshot)
        old_rows=list(reader.rows('events'))
        self.assertEqual(sorted(row['id'] for row in old_rows),sorted(self.passage_ids))
        selections=list(reader.rows('review_selections'))
        status={row['track_id']:row['status'] for row in selections}
        self.assertEqual(status,{str(self.tracks[0][0]):'assigned',str(self.tracks[0][1]):'unresolved',str(self.tracks[0][2]):'unreviewed'})
        old_evaluation=evaluate_study(self.study,self.project,derived={'snapshot':old_snapshot})
        self.assertEqual(old_evaluation['summary'],dict(passages=4,turning_occurrences=1,
            class_counts=dict(LV=2,MV=0,HV=0,MC=0,UNKNOWN=2)))
        saved=deepcopy(self.study);saved['revision']=2
        saved['prototype_profile']['expected_review_selection_sha256']=old_evaluation['review_selection_sha256']
        frozen_snapshot=self.snapshot(saved)
        frozen_evaluation=evaluate_study(saved,self.project,derived={'snapshot':frozen_snapshot})
        package=self.project/'native-old-package'
        manifest=build_package(saved,frozen_evaluation,package,project_root=self.project)
        old_hashes={path.name:hashlib.sha256(path.read_bytes()).hexdigest() for path in package.iterdir()}
        with self.sessions() as db:
            raw_before=db.execute(text('SELECT to_jsonb(p) FROM passage_events p WHERE id=ANY(:ids)'),
                dict(ids=[UUID(value) for value in self.passage_ids])).scalars().all()
        self.commit_review(self.tracks[0][0],'MV',expected=1)
        with self.assertRaisesRegex(SnapshotIntegrityError,'Review selection changed'): self.snapshot(saved)
        fresh=self.snapshot()
        fresh_evaluation=evaluate_study(self.study,self.project,derived={'snapshot':fresh})
        self.assertEqual(fresh_evaluation['summary']['class_counts'],dict(LV=0,MV=2,HV=0,MC=0,UNKNOWN=2))
        new_saved=deepcopy(self.study);new_saved['revision']=3
        new_saved['prototype_profile']['expected_review_selection_sha256']=fresh_evaluation['review_selection_sha256']
        new_snapshot=self.snapshot(new_saved)
        new_evaluation=evaluate_study(new_saved,self.project,derived={'snapshot':new_snapshot})
        new_package=self.project/'native-new-package'
        new_manifest=build_package(new_saved,new_evaluation,new_package,project_root=self.project)
        self.assertEqual({row['study_class']:int(row['observed_passages'])
            for row in read_csv(new_package,new_manifest,'class_summary')},dict(LV=0,MV=2,HV=0,MC=0,UNKNOWN=2))
        self.assertEqual({row['study_class']:int(row['observed_passages'])
            for row in read_csv(package,manifest,'class_summary')},dict(LV=2,MV=0,HV=0,MC=0,UNKNOWN=2))
        rebuilt=self.project/'native-old-rebuilt'
        rebound=build_package(saved,frozen_evaluation,rebuilt,project_root=self.project)
        self.assertEqual(read_csv(rebuilt,rebound,'raw_passages'),read_csv(package,manifest,'raw_passages'))
        self.assertEqual(read_csv(rebuilt,rebound,'operator_reviews'),read_csv(package,manifest,'operator_reviews'))
        self.assertEqual({path.name:hashlib.sha256(path.read_bytes()).hexdigest() for path in package.iterdir()},old_hashes)
        with self.sessions() as db:
            raw_after=db.execute(text('SELECT to_jsonb(p) FROM passage_events p WHERE id=ANY(:ids)'),
                dict(ids=[UUID(value) for value in self.passage_ids])).scalars().all()
        self.assertEqual(sorted(raw_before,key=lambda row:row['id']),sorted(raw_after,key=lambda row:row['id']))

    def test_native_asgi_interleaved_request_scopes_propagate_and_reset(self):
        from traffic_api.operator_review_api import create_operator_review_router
        barrier=Barrier(2);lock=Lock();observations=[];calls=[0]
        def observed_router(**kwargs):
            original=kwargs['scope_provider']
            def observed_scope():
                with lock:
                    calls[0]+=1;paired=calls[0]<=2
                if paired:barrier.wait(timeout=10)
                value=original()
                with lock:observations.append(value)
                return value
            return create_operator_review_router(**{**kwargs,'scope_provider':observed_scope})
        with patch('traffic_api.prototype_app.create_operator_review_router',side_effect=observed_router):
            app=create_prototype_app(controller=self.controller_boundary(),session_factory=self.sessions,
                project_root=self.project,frontend_dist=self.build)
        self.addCleanup(lambda: app.state.study_router.study_package_jobs.close(cancel=True,timeout=10))
        async def exercise():
            transport=httpx.ASGITransport(app=app,client=('127.0.0.1',12345))
            async with httpx.AsyncClient(transport=transport,base_url='http://127.0.0.1:18086') as client:
                urls=[f'/api/prototype/tracks/{self.tracks[index][0]}/reviews?run_id={run}'
                    for index,run in enumerate((self.binding['run_id'],self.other_run))]
                responses=await asyncio.gather(*(client.get(url) for url in urls))
                for index,response in enumerate(responses):
                    self.assertEqual(response.status_code,200,response.text)
                    self.assertEqual(response.json()['target']['camera_id'],str(self.cameras[index]))
                    self.assertEqual(response.json()['target']['session_id'],str(self.sids[index]))
                target=f'/api/prototype/tracks/{self.tracks[0][0]}/reviews'
                for suffix,status in (('',422),('?run_id='+str(uuid4()),404),('?run_id='+self.other_run,404)):
                    response=await client.get(target+suffix)
                    self.assertEqual(response.status_code,status,response.text)
                    self.assertEqual(response.headers['cache-control'],'no-store')
                response=await client.get(urls[0])
                self.assertEqual(response.status_code,200,response.text)
                self.assertEqual(response.json()['target']['session_id'],str(self.sids[0]))
                self.assertEqual((await client.get('/api/system/status')).status_code,404)
        asyncio.run(exercise())
        self.assertEqual(set(observations[:2]),set(self.scopes))
        self.assertEqual(observations[-1],self.scopes[0])

    def test_real_study_routes_save_reload_correct_cut_conflict_and_old_job_identity(self):
        app=create_prototype_app(controller=self.controller_boundary(),session_factory=self.sessions,
            project_root=self.project,frontend_dist=self.build)
        with TestClient(app,base_url='http://127.0.0.1:18086',client=('127.0.0.1',12345)) as client:
            def ok(response):
                self.assertEqual(response.status_code,200,response.text);return response.json()
            document=ok(client.post('/api/studies',json=self.study))['study']
            study_path='/api/studies/'+document['study_id']
            track=self.tracks[0][0]
            review_path=f'/api/prototype/tracks/{track}/reviews?run_id={self.binding["run_id"]}'
            first_request=self.request(track,'LV')
            first=ok(client.post(review_path,json=first_request))
            self.assertFalse(first['reattached'])
            preview=ok(client.post(study_path+'/evaluate',json={}))['evaluation']
            self.assertEqual(preview['summary']['class_counts'],dict(LV=2,MV=0,HV=0,MC=0,UNKNOWN=2))
            document['prototype_profile']['expected_review_selection_sha256']=preview['review_selection_sha256']
            document=ok(client.put(study_path,json=dict(expected_revision=1,study=document)))['study']
            self.assertEqual(document['revision'],2)
            self.assertEqual(ok(client.get(study_path))['study'],document)
            job_id=str(uuid4())
            submitted=ok(client.post(study_path+'/package-jobs',json=dict(expected_revision=2,job_id=job_id)))['job']
            thread=app.state.study_router.study_package_jobs.thread
            if thread is not None:
                thread.join(30)
                self.assertFalse(thread.is_alive(),'Synthetic package job failed to finish')
            old=ok(client.get(study_path+'/package-jobs/'+job_id))['job']
            self.assertEqual(old['state'],'completed',old.get('error'))
            old_manifest=deepcopy(old['manifest'])
            correction=ok(client.post(review_path,json=self.request(track,'MV',expected=1)))
            self.assertEqual(correction['head_revision'],2)
            self.assertEqual(ok(client.get(review_path))['current_review']['study_class'],'MV')
            historical=ok(client.post(review_path,json=first_request))
            self.assertTrue(historical['reattached']);self.assertEqual(historical['head_revision'],2)
            self.assertEqual(historical['review']['study_class'],'LV')
            stale=client.post(study_path+'/evaluate',json={})
            self.assertEqual(stale.status_code,409,stale.text)
            document['prototype_profile']['expected_review_selection_sha256']=None
            document=ok(client.put(study_path,json=dict(expected_revision=2,study=document)))['study']
            fresh=ok(client.post(study_path+'/evaluate',json={}))['evaluation']
            self.assertEqual(fresh['summary']['class_counts'],dict(LV=0,MV=2,HV=0,MC=0,UNKNOWN=2))
            self.assertNotEqual(fresh['review_selection_sha256'],preview['review_selection_sha256'])
            document['prototype_profile']['expected_review_selection_sha256']=fresh['review_selection_sha256']
            document=ok(client.put(study_path,json=dict(expected_revision=3,study=document)))['study']
            self.assertEqual(document['revision'],4)
            new_job_id=str(uuid4())
            ok(client.post(study_path+'/package-jobs',json=dict(expected_revision=4,job_id=new_job_id)))
            thread=app.state.study_router.study_package_jobs.thread
            if thread is not None:
                thread.join(30)
                self.assertFalse(thread.is_alive(),'New correction package job failed to finish')
            new_job=ok(client.get(study_path+'/package-jobs/'+new_job_id))['job']
            self.assertEqual(new_job['state'],'completed',new_job.get('error'))
            self.assertEqual(new_job['manifest']['revision'],4)
            self.assertEqual(new_job['manifest']['review_selection_sha256'],fresh['review_selection_sha256'])
            self.assertNotEqual(new_job['manifest']['review_selection_sha256'],old_manifest['review_selection_sha256'])
            reattached=ok(client.post(study_path+'/package-jobs',json=dict(expected_revision=2,job_id=job_id)))['job']
            self.assertEqual((reattached['revision'],reattached['manifest']),(2,old_manifest))
            self.assertEqual(ok(client.get(study_path))['study']['revision'],4)
            for entry in old_manifest['files']:
                response=client.get(f'{study_path}/files/{job_id}/{entry["name"]}')
                self.assertEqual(response.status_code,200,response.text[:200] if response.status_code!=200 else '')
                self.assertEqual(hashlib.sha256(response.content).hexdigest(),entry['sha256'])
            legacy=self.study.copy();legacy['schema_version']=1
            response=client.post('/api/studies',json=legacy)
            self.assertEqual(response.status_code,404,response.text)
            self.assertFalse(any(getattr(route,'path','').endswith('/recording') for route in app.routes))
            self.assertIn(client.post(study_path+'/recording',json={}).status_code,(404,405))


@contextmanager
def controller_boundary_fixture(scenario='complete', *, analysis_slot=None, imported_profile=None,
                                import_execution_profile=None, classification_policy=None):
    """Real controller/validator with no subprocess or PostgreSQL connection.

    Identity, worker pipes and ingress/drain responses are boundary doubles.
    This establishes controller decisions, not real DB replay or OS termination.
    """
    from threading import Event
    with tempfile.TemporaryDirectory(prefix='prototype-lifecycle-contract-') as temporary:
        root=Path(temporary).resolve();project=root/'verify/project';project.mkdir(parents=True)
        source=root/'input.bin';source.write_bytes(b'SYNTHETIC finite fixture')
        model=root/'model.bin';model.write_bytes(b'SYNTHETIC never loaded')
        sha=lambda path:hashlib.sha256(path.read_bytes()).hexdigest()
        adaptive_model = adaptive_profile = None
        if imported_profile is not None and imported_profile[1] == 1280:
            medium = root/'medium-model.bin'
            medium.write_bytes(b'SYNTHETIC separate imported model')
            adaptive_model = (str(uuid4()), medium, sha(medium))
            adaptive_profile = {'tracker_profile': 'confirmed-relative-center', 'input_size': 1280,
                'model_sha256': adaptive_model[2], 'tracker': {'algorithm': 'motion_v2', 'min_confidence': 0.27,
                    'min_hits': 3, 'max_lost_seconds': 1.5, 'confirmed_relative_center_limit': 0.75}}
        origin=datetime(2026,11,9,8,tzinfo=timezone.utc)
        item=InputSpec('fixture','Synthetic lifecycle fixture',source,sha(source),str(uuid4()),model,sha(model),origin,'test',2)
        alternate=InputSpec('alternate','Alternate declared fixture',source,sha(source),item.model_id,model,sha(model),origin,'test',2)
        counting,turning=_contexts();camera=str(uuid4())
        config=RunConfig(1,camera,counting,turning,run_config_sha256(camera_id=camera,counting_context=counting,turning_context=turning))
        submitted=[];blocked=Event();released=Event();signals=[];spawns=[]
        native_connect=sqlite3.connect
        @contextmanager
        def closed_connection(*args,**kwargs):
            connection=native_connect(*args,**kwargs)
            try:
                with connection:yield connection
            finally:connection.close()
        class IdentitySession:
            def __enter__(self):return self
            def __exit__(self,*args):return False
            def execute(self,statement):
                return SimpleNamespace(one=lambda:(str(root/'private-pg/data'),'55437','prototype_demo','prototype_owner'))
            def get(self,entity,identity):
                if entity is ModelVersion:
                    sha256 = adaptive_model[2] if adaptive_model and str(identity) == adaptive_model[0] else item.model_sha256
                    return SimpleNamespace(weights_sha256=sha256)
                if entity is AnalysisSession:return SimpleNamespace(last_frame_id=0 if scenario=='watermark' else 2,ended_at=origin)
                raise AssertionError('Unexpected identity entity')
            def scalar(self,statement):return 0
        class WriterBoundary:
            def __init__(self,url,journal,**kwargs):
                self.journal=journal
                with closed_connection(journal) as db:db.execute('CREATE TABLE track_outbox(id INTEGER)')
            def prepare_capture(self,*args,**kwargs):pass
            def open(self):pass
            def submit_frame(self,camera,sid,frame_id,timestamp,objects,**kwargs):
                submitted.append((frame_id,timestamp,deepcopy(kwargs)))
                if scenario=='stalled' and frame_id==1:
                    with closed_connection(self.journal) as db:db.execute('INSERT INTO track_outbox VALUES(1)')
                return True
            def snapshot(self):
                with closed_connection(self.journal) as db:return dict(journal_pending=db.execute('SELECT COUNT(*) FROM track_outbox').fetchone()[0])
            def end_session(self,*args):return True
            def close(self,**kwargs):return dict(completed=scenario!='close_incomplete')
            def _replay(self,db):
                if scenario!='stalled':db.execute('DELETE FROM track_outbox')
        validator=AnalysisSupervisor(root/'never-python',root/'never-worker',model,'test://not-opened',root/'logs',
            lambda:False,requested_engine='openvino',requested_device='cpu',cpu_threads=6)
        class FiniteStream(io.StringIO):
            def readline(self,*args):
                result=super().readline(*args)
                if not result and scenario=='stop':
                    blocked.set()
                    if not released.wait(10):raise AssertionError('Owned stop did not release fake pipe')
                return result
        class Executor:
            def spawn(self,command):
                sid=command.argv[command.argv.index('--session-id')+1]
                anchor=dict(schema_version=1,epoch='synthetic-lifecycle',anchor_pts=900000,time_base_num=1,
                    time_base_den=90000,anchor_utc='2026-11-09T08:00:00.000000Z',origin_kind='test',mapping_method='declared_offline_first_pts')
                rows=[dict(type='ready',session_id=sid,runtime_backend='openvino',execution_provider='OpenVINOCPU',
                    device='cpu',requested_device='cpu',fallback_reason=None)]
                if imported_profile is not None:
                    threads, _, requests = imported_profile
                    rows[0]['runtime_properties'] = dict(requested_threads=threads, effective_threads=threads,
                        core_type='PCORE_ONLY', num_streams=requests, precision='FP32', inference_requests=requests)
                if adaptive_profile is not None:
                    rows[0]['recording_analysis_profile'] = deepcopy(adaptive_profile)
                    if scenario == 'wrong_analysis_profile':
                        rows[0]['recording_analysis_profile']['tracker_profile'] = 'default'
                if import_execution_profile is not None:
                    rows[0].update(import_execution_profile)
                    if scenario == 'wrong_runtime_manifest':
                        rows[0]['runtime_manifest_sha256'] = 'e' * 64
                    if scenario == 'wrong_tf32_type':
                        rows[0]['use_tf32'] = False
                    if scenario == 'cuda_fallback':
                        rows[0].update(execution_provider='CPUExecutionProvider', device='cpu', fallback_reason='fallback')
                for number,pts,stamp in ((1,900000,'2026-11-09T08:00:00.000000Z'),(2,990000,'2026-11-09T08:00:01.000000Z')):
                    clock=dict(epoch=anchor['epoch'],pts=pts,time_base_num=1,time_base_den=90000,observation_anchor=deepcopy(anchor))
                    if number==2 and scenario=='base_change':
                        clock.update(pts=495000,time_base_den=45000)
                        clock['observation_anchor'].update(anchor_pts=450000,time_base_den=45000)
                    if number==2 and scenario=='anchor_change':
                        clock['observation_anchor']['anchor_pts']=990000  # Still valid alone; not the first file anchor.
                        stamp='2026-11-09T08:00:00.000000Z'
                    row=dict(type='frame',session_id=sid,frame_id=number,timestamp=stamp,width=64,height=64,
                        inference_ms=1.,inference_fps=1.,objects=[],image_jpeg_base64=base64.b64encode(b'\xff\xd8TEST_ONLY\xff\xd9').decode(),source_time=clock)
                    if validator._validate_frame(row,sid) is None:raise AssertionError('Witness failed actual frame validator')
                    rows.append(row)
                child=SimpleNamespace(stdout=FiniteStream(''.join(json.dumps(row)+'\n' for row in rows)),
                    stderr=io.StringIO(''),returncode=None if scenario=='stop' else 0)
                child.poll=lambda:child.returncode
                spawns.append(child);return child
            def request_stop(self,child):signals.append(child);child.returncode=0;released.set()
            def wait(self,child,timeout_seconds):return child.returncode
            def kill(self,child):signals.append(child);child.returncode=-9;released.set()
        def command(spec):
            receipt=root/'fake-launch.json'
            prefix=(str(project/'.toolchain/python/cpython-3.12-windows-x86_64-none/python.exe'),'-I','-S',
                str(root/'private_bootstrap.py'),'--',str(project/'vision/worker.py'))
            argv=('--input-file',str(source),'--device','cpu','--engine','openvino','--weights',str(model),
                '--session-id',spec.session_id,'--offline-origin',origin.isoformat(),'--offline-origin-kind','test',
                '--tracker','motion','--input-size','640','--cpu-threads','6','--cpu-core-type','performance',
                '--opencv-threads','1','--inference-requests','1','--max-frames','2','--pipelined-output')
            return WorkerCommand(prefix+argv,project,dict(PROTOTYPE_ENV='vision',PROTOTYPE_WORKER_LAUNCH_RECEIPT=str(receipt)),receipt)
        def retain(value,run_id,directory):
            return dict(mode='retained_input_copy',sha256=item.input_sha256,bytes=source.stat().st_size,
                duration_seconds=None,duration_basis='unknown',manifest_sha256='a'*64)
        with patch('traffic_api.prototype_run_controller.TrackWriter',WriterBoundary), \
                patch('traffic_api.prototype_run_controller.sqlite3.connect',side_effect=closed_connection):
            kwargs=dict(private_root=root,session_factory=IdentitySession,inputs={'fixture':item,'alternate':alternate},
                run_config=config,command_factory=command,executor=Executor(),frame_validator=validator,
                retention_adapter=retain,analysis_slot=analysis_slot,import_execution_profile=import_execution_profile,
                classification_policy=classification_policy)
            imported = SimpleNamespace(input_id='import-' + '1' * 32, path=source, label='Imported fixture',
                input_sha256=sha(source), origin=origin, origin_kind='test')
            if imported_profile is not None:
                kwargs.update(recording_imports={imported.input_id: imported}, imported_camera_id=str(uuid4()),
                    imported_command_factory=command, imported_command_validator=lambda *_: None,
                    imported_executor=Executor(), imported_retention_adapter=retain, imported_cpu_profile=imported_profile,
                    imported_model=adaptive_model, imported_analysis_profile=adaptive_profile)
            controller=PrototypeRunController(**kwargs)
            try:
                yield SimpleNamespace(controller=controller,kwargs=kwargs,root=root,config=config,submitted=submitted,
                    blocked=blocked,released=released,signals=signals,spawns=spawns,imported=imported)
            finally:
                released.set()
                if not controller.close(timeout=10)['completed']:raise AssertionError('Fixture controller did not stop')


class PrototypeControllerBoundaryTests(unittest.TestCase):
    cuda_execution_profile = {'runtime_backend': 'onnxruntime', 'requested_device': 'cuda',
        'execution_provider': 'CUDAExecutionProvider', 'device': 'cuda:0', 'use_tf32': 0,
        'runtime_manifest_sha256': 'a' * 64}

    def join_run(self,fixture,run_id):
        thread=fixture.controller._live[run_id].thread
        thread.join(10);self.assertFalse(thread.is_alive(),'Synthetic controller run did not finish')
        return fixture.controller.get_run(run_id)

    def admit(self,fixture):
        payload=dict(operation_id=str(uuid4()),input_id='fixture',expected_config_sha256=fixture.config.config_sha256)
        return payload,fixture.controller.start(payload)

    def test_adaptive_import_binds_model_ready_profile_policy_and_worker_trace(self):
        with controller_boundary_fixture(imported_profile=(6, 1280, 1)) as fixture:
            controller = fixture.controller
            view = controller.import_view(fixture.imported)
            model_id, _, model_sha256 = fixture.kwargs['imported_model']
            self.assertEqual((view['model_id'], view['model_sha256']), (model_id, model_sha256))
            baseline = run_config_sha256(camera_id=controller._import_config.camera_id,
                counting_context={'version': 1, 'lines': []}, turning_context=None, input_size=1280)
            self.assertNotEqual(view['config_sha256'], baseline)
            run_id = controller.start(dict(operation_id=str(uuid4()), input_id=view['input_id'],
                expected_config_sha256=view['config_sha256']))['run_id']
            final = self.join_run(fixture, run_id)
            directory = fixture.root / 'runs' / run_id
            manifest = json.loads((directory / 'manifest.json').read_bytes())
            self.assertEqual((final['state'], final['accepted_frames']), ('completed', 2))
            self.assertEqual(final['recording_pilot_policy'], manifest['recording_pilot_policy'])
            self.assertEqual(final['recording_pilot_policy'], 'adaptive')
            self.assertEqual(final['worker_trace_sha256'], hashlib.sha256((directory / 'worker.ndjson').read_bytes()).hexdigest())
            self.assertEqual(controller._validator.input_size, 640)
            self.assertNotIn('recording_execution_profile', final)
            self.assertNotIn('recording_execution_profile', manifest)

    def test_adaptive_import_rejects_a_different_runtime_tracker_profile(self):
        with controller_boundary_fixture('wrong_analysis_profile', imported_profile=(6, 1280, 1)) as fixture:
            controller = fixture.controller
            view = controller.import_view(fixture.imported)
            run_id = controller.start(dict(operation_id=str(uuid4()), input_id=view['input_id'],
                expected_config_sha256=view['config_sha256']))['run_id']
            final = self.join_run(fixture, run_id)
            self.assertEqual((final['state'], final['error_code'], final['accepted_frames']),
                             ('failed', 'worker_recording_analysis_profile_rejected', 0))
            self.assertNotIn('worker_trace_sha256', final)

    def test_uvh26_policy_is_sealed_and_returned_to_the_recording_report(self):
        with controller_boundary_fixture(imported_profile=(6, 1280, 1), classification_policy='uvh26') as fixture:
            controller = fixture.controller
            view = controller.import_view(fixture.imported)
            run_id = controller.start(dict(operation_id=str(uuid4()), input_id=view['input_id'],
                expected_config_sha256=view['config_sha256']))['run_id']
            final = self.join_run(fixture, run_id)
            directory = fixture.root / 'runs' / run_id
            manifest = json.loads((directory / 'manifest.json').read_bytes())
            self.assertEqual(final['state'], 'completed')
            self.assertEqual(manifest['recording_pilot_policy'], 'uvh26')
            self.assertEqual(controller.resolve_recording_report(run_id)['recording_pilot_policy'], 'uvh26')
            final['recording_pilot_policy'] = 'adaptive'
            (directory / 'status.json').write_text(json.dumps(final), encoding='utf-8')
            with self.assertRaisesRegex(PrototypeRunError, 'run_manifest_conflict'):
                controller.resolve_recording_report(run_id)

    def test_cuda_execution_profile_requires_repaired_imports(self):
        for imported_profile in (None, (4, 640, 3)):
            with self.subTest(imported_profile=imported_profile), self.assertRaises(PrototypeRunError) as failure:
                with controller_boundary_fixture(imported_profile=imported_profile,
                                                 import_execution_profile=self.cuda_execution_profile):
                    self.fail('Unofficial CUDA profile was admitted')
            self.assertEqual(failure.exception.code, 'invalid_imported_execution_profile')

    def test_cuda_import_seals_exact_profile_and_archived_reads_remain_independent(self):
        with controller_boundary_fixture(imported_profile=(6, 1280, 1),
                                         import_execution_profile=self.cuda_execution_profile) as fixture:
            controller = fixture.controller
            view = controller.import_view(fixture.imported)
            cpu_config = run_config_sha256(camera_id=controller._import_config.camera_id,
                counting_context={'version': 1, 'lines': []}, turning_context=None, input_size=1280,
                recording_analysis_profile=fixture.kwargs['imported_analysis_profile'])
            self.assertNotEqual(cpu_config, view['config_sha256'])
            run_id = controller.start(dict(operation_id=str(uuid4()), input_id=view['input_id'],
                expected_config_sha256=view['config_sha256']))['run_id']
            final = self.join_run(fixture, run_id)
            directory = fixture.root / 'runs' / run_id
            manifest_path, status_path = directory / 'manifest.json', directory / 'status.json'
            manifest_bytes, status_bytes = manifest_path.read_bytes(), status_path.read_bytes()
            self.assertEqual((final['state'], final['accepted_frames']), ('completed', 2))
            self.assertEqual(controller._validator.requested_engine, 'openvino')
            self.assertEqual(controller._validator.requested_device, 'cpu')
            for value in (final, json.loads(manifest_bytes), controller.resolve_recording_report(run_id)):
                self.assertEqual(value['recording_execution_profile'], self.cuda_execution_profile)

            with patch.object(controller, '_tracking_timeline_provider') as legacy_clock:
                with self.assertRaises(PrototypeRunError) as legacy:
                    controller.get_tracking_history(run_id)
                self.assertEqual((legacy.exception.status_code, legacy.exception.code),
                                 (409, 'tracking_history_unavailable'))
                legacy_clock.assert_not_called()

            restarted = PrototypeRunController(**{**fixture.kwargs, 'import_execution_profile': None})
            self.addCleanup(restarted.close)
            self.assertEqual(restarted.import_view(fixture.imported)['config_sha256'], cpu_config)
            self.assertEqual(restarted.resolve_recording_report(run_id)['recording_execution_profile'],
                             self.cuda_execution_profile)
            self.assertEqual((manifest_path.read_bytes(), status_path.read_bytes()), (manifest_bytes, status_bytes))
            status = json.loads(status_bytes)
            status['recording_execution_profile']['runtime_manifest_sha256'] = 'e' * 64
            status_path.write_text(json.dumps(status), encoding='utf-8')
            with self.assertRaises(PrototypeRunError) as mismatch:
                restarted.resolve_recording_report(run_id)
            self.assertEqual(mismatch.exception.code, 'run_manifest_conflict')

    def test_cuda_import_rejects_ready_manifest_mismatch_tf32_and_provider_fallback(self):
        cases = (('wrong_runtime_manifest', 'worker_recording_execution_profile_rejected'),
                 ('wrong_tf32_type', 'worker_recording_execution_profile_rejected'),
                 ('cuda_fallback', 'worker_runtime_rejected'))
        for scenario, code in cases:
            with self.subTest(scenario=scenario), controller_boundary_fixture(scenario, imported_profile=(6, 1280, 1),
                    import_execution_profile=self.cuda_execution_profile) as fixture:
                controller = fixture.controller
                view = controller.import_view(fixture.imported)
                run_id = controller.start(dict(operation_id=str(uuid4()), input_id=view['input_id'],
                    expected_config_sha256=view['config_sha256']))['run_id']
                final = self.join_run(fixture, run_id)
                self.assertEqual((final['state'], final['error_code'], final['accepted_frames']), ('failed', code, 0))
                self.assertNotIn('worker_trace_sha256', final)

    def test_import_completion_holds_public_state_until_review_and_pilot_finish(self):
        from threading import Event

        slot = AnalysisSlot()
        entered, release = Event(), Event()
        with controller_boundary_fixture(analysis_slot=slot, imported_profile=(4, 640, 3)) as fixture:
            controller = fixture.controller
            def complete(run_id, cancelled, playback_ready):
                playback_ready()
                entered.set()
                if not release.wait(5) or cancelled():
                    return 'unavailable'
                return 'exploratory'

            controller.configure_recording_completion(complete)
            view = controller.import_view(fixture.imported)
            payload = dict(operation_id=str(uuid4()), input_id=view['input_id'],
                           expected_config_sha256=view['config_sha256'])
            run = controller.start(payload)
            run_id = run['run_id']
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(slot.snapshot(), (('file', run_id, False),))
                public = controller.get_run(run_id)
                self.assertEqual((public['state'], public['drain_state'], public['accepted_frames']),
                                 ('draining', 'drained', 2))
                self.assertEqual(public['recording_completion'], {'review': 'ready', 'classification': 'pending'})
                self.assertEqual(controller.list_runs()['items'], [public])
                self.assertEqual(controller.start(payload), public)
                with self.assertRaises(PrototypeRunError) as blocked:
                    controller.start({**payload, 'operation_id': str(uuid4())})
                self.assertEqual(blocked.exception.code, 'run_busy_or_undrained')
                sealed = controller.resolve_recording_report(run_id)
                self.assertEqual(sealed['state'], 'completed')
                with self.assertRaises(PrototypeRunError) as pending:
                    controller.require_recording_results_ready(run_id)
                self.assertEqual((pending.exception.status_code, pending.exception.code),
                                 (409, 'recording_results_preparing'))
                self.assertEqual(controller._validator.cpu_threads, 6)
                self.assertEqual(controller._validator.inference_requests, 1)
            finally:
                release.set()
            self.assertEqual(self.join_run(fixture, run_id)['recording_completion'],
                             {'review': 'ready', 'classification': 'exploratory'})
            self.assertEqual(slot.snapshot(), ())
            self.assertEqual(controller.resolve_recording_report(run_id), sealed)
            controller.require_recording_results_ready(run_id)

    def test_interrupted_import_completion_resumes_without_restarting_analysis(self):
        from threading import Event
        from time import monotonic, sleep

        with controller_boundary_fixture(analysis_slot=AnalysisSlot(), imported_profile=(6, 640, 1)) as fixture:
            entered = Event()
            controller = fixture.controller

            def interrupted(_run_id, cancelled, playback_ready):
                playback_ready()
                entered.set()
                deadline = monotonic() + 5
                while not cancelled() and monotonic() < deadline:
                    sleep(.01)
                return 'unavailable'

            controller.configure_recording_completion(interrupted)
            view = controller.import_view(fixture.imported)
            run_id = controller.start(dict(operation_id=str(uuid4()), input_id=view['input_id'],
                expected_config_sha256=view['config_sha256']))['run_id']
            self.assertTrue(entered.wait(5))
            self.assertTrue(controller.close(timeout=5)['completed'])
            sealed = controller.resolve_recording_report(run_id)

            slot = AnalysisSlot()
            resumed = PrototypeRunController(**{**fixture.kwargs, 'analysis_slot': slot})
            self.addCleanup(resumed.close)
            completed = []

            def finish(selected_id, cancelled, playback_ready):
                self.assertFalse(cancelled())
                self.assertEqual(resumed.resolve_recording_report(selected_id), sealed)
                playback_ready()
                completed.append(selected_id)
                return 'exploratory'

            resumed.configure_recording_completion(finish)
            resumed.resume_recording_completion()
            self.assertFalse(resumed._live[run_id].thread is None)
            resumed._live[run_id].thread.join(5)
            self.assertFalse(resumed._live[run_id].thread.is_alive())
            self.assertEqual(completed, [run_id])
            self.assertEqual(resumed.get_run(run_id)['recording_completion'],
                             {'review': 'ready', 'classification': 'exploratory'})
            self.assertEqual(resumed.resolve_recording_report(run_id), sealed)
            self.assertEqual(len(fixture.spawns), 1)
            self.assertEqual(slot.snapshot(), ())

    def test_import_sidecar_write_failure_releases_the_drained_recording(self):
        from unittest.mock import Mock

        slot = AnalysisSlot()
        with controller_boundary_fixture(analysis_slot=slot, imported_profile=(6, 640, 1)) as fixture:
            controller = fixture.controller
            finalizer = Mock()
            controller.configure_recording_completion(finalizer)
            view = controller.import_view(fixture.imported)
            with patch.object(controller, '_save_completion', side_effect=OSError('completion storage failed')):
                with self.assertLogs('traffic_api.prototype_run_controller', level='ERROR'):
                    run_id = controller.start(dict(operation_id=str(uuid4()), input_id=view['input_id'],
                        expected_config_sha256=view['config_sha256']))['run_id']
                    status = self.join_run(fixture, run_id)
            self.assertEqual((status['state'], status['journal_pending']), ('completed', 0))
            self.assertEqual(slot.snapshot(), ())
            finalizer.assert_not_called()

    def test_unpublished_run_does_not_block_retry_or_fresh_start_after_restart(self):
        from traffic_api import prototype_run_controller as controller_module

        atomic = controller_module._atomic
        for failed_file, restart in (('manifest.json', False), ('status.json', True)):
            with self.subTest(failed_file=failed_file, restart=restart):
                slot = AnalysisSlot()
                with controller_boundary_fixture(analysis_slot=slot) as fixture:
                    payload = dict(operation_id=str(uuid4()), input_id='fixture',
                                   expected_config_sha256=fixture.config.config_sha256)

                    def fail_publication(path, value):
                        if path.name == failed_file:
                            path.with_name(f'.{path.name}.{uuid4().hex}.tmp').write_bytes(b'partial preparation')
                            raise OSError('injected run publication failure')
                        return atomic(path, value)

                    with patch.object(controller_module, '_atomic', side_effect=fail_publication):
                        with self.assertRaisesRegex(OSError, 'injected run publication failure'):
                            fixture.controller.start(payload)
                    abandoned, = (fixture.root / 'runs').iterdir()
                    preserved = {path.name: path.read_bytes() for path in abandoned.iterdir()}
                    self.assertFalse((abandoned / 'status.json').exists())
                    self.assertEqual(slot.snapshot(), ())
                    self.assertEqual(fixture.spawns, [])
                    self.assertEqual(fixture.controller.list_runs()['items'], [])

                    if restart:
                        self.assertTrue(fixture.controller.close()['completed'])
                        fixture.controller = PrototypeRunController(**{**fixture.kwargs, 'analysis_slot': AnalysisSlot()})
                        payload = {**payload, 'operation_id': str(uuid4())}
                    try:
                        run = fixture.controller.start(payload)
                        self.assertEqual(self.join_run(fixture, run['run_id'])['state'], 'completed')
                        self.assertEqual(fixture.controller.start(payload)['run_id'], run['run_id'])
                        self.assertEqual(len(fixture.spawns), 1)
                        self.assertEqual([item['run_id'] for item in fixture.controller.list_runs()['items']],
                                         [run['run_id']])
                        self.assertEqual({path.name: path.read_bytes() for path in abandoned.iterdir()}, preserved)
                    finally:
                        self.assertTrue(fixture.controller.close()['completed'])

    def test_missing_status_with_worker_evidence_does_not_allow_a_fresh_run(self):
        with controller_boundary_fixture() as fixture:
            directory = fixture.root / 'runs' / str(uuid4())
            directory.mkdir()
            (directory / 'worker.ndjson').write_text('preserve existing evidence', encoding='utf-8')
            payload = dict(operation_id=str(uuid4()), input_id='fixture',
                           expected_config_sha256=fixture.config.config_sha256)
            with self.assertRaises(PrototypeRunError) as error:
                fixture.controller.start(payload)
            self.assertEqual((error.exception.status_code, error.exception.code), (503, 'run_storage_unavailable'))
            self.assertEqual(fixture.spawns, [])
            self.assertTrue((directory / 'worker.ndjson').is_file())

    def test_restart_recovers_preparation_only_without_its_operation_receipt(self):
        from traffic_api import prototype_run_controller as controller_module

        atomic = controller_module._atomic
        for boundary in ('before_receipt', 'after_receipt', 'mismatched_status'):
            with self.subTest(boundary=boundary), controller_boundary_fixture() as fixture:
                operation = str(uuid4())
                payload = dict(operation_id=operation, input_id='fixture',
                               expected_config_sha256=fixture.config.config_sha256)

                def interrupt_at_receipt(path, value):
                    if path.name == operation + '.json':
                        if boundary == 'after_receipt':
                            atomic(path, value)
                        raise SystemExit('simulated process exit at receipt publication')
                    return atomic(path, value)

                with patch.object(controller_module, '_atomic', side_effect=interrupt_at_receipt):
                    with self.assertRaises(SystemExit):
                        fixture.controller.start(payload)
                self.assertEqual(fixture.spawns, [])
                abandoned, = (fixture.root / 'runs').iterdir()
                status_path = abandoned / 'status.json'
                status = json.loads(status_path.read_bytes())
                self.assertEqual(status['state'], 'preparing')
                if boundary == 'mismatched_status':
                    atomic(status_path, {**status, 'session_id': str(uuid4())})
                preserved = status_path.read_bytes()
                self.assertTrue(fixture.controller.close()['completed'])

                slot = AnalysisSlot()
                fixture.controller = PrototypeRunController(**{**fixture.kwargs, 'analysis_slot': slot})
                if boundary == 'before_receipt':
                    self.assertEqual(slot.snapshot(), ())
                    self.assertEqual(fixture.controller.list_runs()['items'], [])
                    run = fixture.controller.start(payload)
                    self.assertNotEqual(run['run_id'], abandoned.name)
                    self.assertEqual(self.join_run(fixture, run['run_id'])['state'], 'completed')
                    self.assertEqual(fixture.controller.start(payload)['run_id'], run['run_id'])
                    self.assertEqual([item['run_id'] for item in fixture.controller.list_runs()['items']],
                                     [run['run_id']])
                    self.assertEqual(len(fixture.spawns), 1)
                    self.assertEqual(status_path.read_bytes(), preserved)
                else:
                    self.assertEqual(slot.snapshot(), (('file', abandoned.name, True),))
                    self.assertEqual(fixture.controller.get_run(abandoned.name)['state'], 'interrupted')
                    with self.assertRaises(PrototypeRunError) as error:
                        fixture.controller.start({**payload, 'operation_id': str(uuid4())})
                    self.assertEqual(error.exception.code, 'run_busy_or_undrained')
                    self.assertEqual(fixture.spawns, [])

    def test_same_epoch_base_or_first_anchor_change_is_rejected_before_second_ingress(self):
        for scenario in ('base_change','anchor_change'):
            with self.subTest(scenario=scenario),controller_boundary_fixture(scenario) as fixture:
                payload,run=self.admit(fixture)
                final=self.join_run(fixture,run['run_id'])
                self.assertEqual([row[0] for row in fixture.submitted],[1])
                self.assertEqual((final['state'],final['accepted_frames'],final['rejected_frames']),('failed',1,1))
                self.assertEqual(final['error_code'],'prototype_file_clock_mismatch')

    def test_owned_stop_exact_retry_busy_and_operation_conflict_do_not_spawn_another_worker(self):
        with controller_boundary_fixture('stop') as fixture:
            payload,run=self.admit(fixture)
            self.assertTrue(fixture.blocked.wait(10),'Valid callback stream did not reach controlled EOF barrier')
            self.assertEqual(fixture.controller.start(payload)['run_id'],run['run_id'])
            for changed,code in (({**payload,'operation_id':str(uuid4())},'run_busy_or_undrained'),
                    ({**payload,'input_id':'alternate'},'run_operation_conflict')):
                with self.assertRaises(PrototypeRunError) as caught:fixture.controller.start(changed)
                self.assertEqual((caught.exception.status_code,caught.exception.code),(409,code))
            fixture.controller.stop(run['run_id'])
            final=self.join_run(fixture,run['run_id'])
            self.assertEqual((final['state'],final['drain_state'],final['journal_pending']),('stopped','drained',0))
            self.assertEqual((final['accepted_frames'],final['rejected_frames']),(2,0))
            self.assertEqual(fixture.controller.stop(run['run_id']),final)
            self.assertEqual(len(fixture.spawns),1)
            self.assertTrue(fixture.signals);self.assertTrue(all(child is fixture.spawns[0] for child in fixture.signals))
            self.assertEqual(fixture.controller.resolve_run(run['run_id'],run['run_manifest_sha256'])['state'],'stopped')

    def test_close_replay_or_watermark_failure_cannot_be_resolved_as_drained_success(self):
        for scenario,code in (('close_incomplete','prototype_journal_close_incomplete'),
                ('stalled','prototype_drain_stalled'),('watermark','prototype_PG_watermark_incomplete')):
            with self.subTest(scenario=scenario),controller_boundary_fixture(scenario) as fixture:
                payload,run=self.admit(fixture);final=self.join_run(fixture,run['run_id'])
                self.assertEqual(final['state'],'failed');self.assertEqual(final['drain_state'],'failed')
                self.assertEqual(final['error_code'],code)
                if scenario=='stalled':self.assertEqual(final['journal_pending'],1)
                with self.assertRaises(PrototypeRunError) as caught:
                    fixture.controller.resolve_run(run['run_id'],run['run_manifest_sha256'])
                self.assertEqual((caught.exception.status_code,caught.exception.code),(409,'run_not_terminal_drained'))

    def test_terminal_binding_is_owned_and_restart_never_restarts_nonterminal_work(self):
        with controller_boundary_fixture() as fixture:
            payload,run=self.admit(fixture);final=self.join_run(fixture,run['run_id'])
            self.assertEqual((final['state'],final['drain_state'],final['accepted_frames']),('completed','drained',2))
            binding=fixture.controller.resolve_run(run['run_id'],run['run_manifest_sha256'])
            self.assertEqual((binding['run_id'],binding['session_id']),(run['run_id'],run['session_id']))
            binding['state']='changed caller copy'
            self.assertEqual(fixture.controller.get_run(run['run_id'])['state'],'completed')
            with self.assertRaises(PrototypeRunError) as caught:fixture.controller.resolve_run(run['run_id'],'0'*64)
            self.assertEqual(caught.exception.code,'run_manifest_conflict')
            path=fixture.root/'runs'/run['run_id']/'status.json'
            prior=json.loads(path.read_bytes());prior.update(state='running',drain_state='pending',journal_pending=1)
            path.write_text(json.dumps(prior),encoding='utf-8')
            restarted=PrototypeRunController(**fixture.kwargs)
            try:
                current=restarted.get_run(run['run_id'])
                self.assertEqual((current['state'],current['drain_state'],current['error_code']),
                    ('interrupted','unknown','run_process_interrupted'))
                with self.assertRaises(PrototypeRunError) as caught:
                    restarted.start({**payload,'operation_id':str(uuid4())})
                self.assertEqual(caught.exception.code,'run_busy_or_undrained')
                self.assertEqual(len(fixture.spawns),1)
            finally:self.assertTrue(restarted.close(timeout=10)['completed'])


class ImportedRecordingSnapshotTrackTests(unittest.TestCase):
    def test_population_is_exact_run_and_overlapping_tracks_only(self):
        from sqlalchemy import Column, MetaData, Table, create_engine
        from traffic_api.models import VehicleTrack
        from traffic_api.study_snapshot import _imported_track_ids

        columns = (
            'id', 'camera_id', 'session_id', 'model_version_id', 'source_track_id',
            'started_at', 'ended_at', 'last_seen_at',
        )
        source = VehicleTrack.__table__
        schema = MetaData()
        table = Table(source.name, schema, *(Column(name, source.c[name].type) for name in columns))
        start = datetime(2000, 1, 1, tzinfo=timezone.utc)
        end = start + timedelta(seconds=10)
        camera_id, session_id, model_id = uuid4(), uuid4(), uuid4()
        baseline = dict(camera_id=camera_id, session_id=session_id, model_version_id=model_id,
                        source_track_id=1, started_at=start, ended_at=None, last_seen_at=None)

        def track(**overrides):
            return {**baseline, 'id': uuid4(), **overrides}

        touches_start = track(started_at=start-timedelta(seconds=2), last_seen_at=start)
        overlaps = track(started_at=end-timedelta(seconds=1), last_seen_at=end)
        observed_in_window = track(started_at=start+timedelta(seconds=1))
        excludes = [
            track(started_at=end),
            track(started_at=start-timedelta(seconds=2), last_seen_at=start-timedelta(microseconds=1)),
            track(started_at=start-timedelta(seconds=2), ended_at=start+timedelta(seconds=1)),
            track(camera_id=uuid4()), track(session_id=uuid4()), track(model_version_id=uuid4()),
            track(source_track_id=None), track(source_track_id=0),
        ]
        engine = create_engine('sqlite://')
        self.addCleanup(engine.dispose)
        with engine.begin() as db:
            schema.create_all(db)
            db.execute(table.insert(), [touches_start, overlaps, observed_in_window, *excludes])
            selected = set(db.scalars(_imported_track_ids(camera_id, session_id, model_id, start, end)))
        self.assertEqual(selected, {touches_start['id'], overlaps['id'], observed_in_window['id']})
