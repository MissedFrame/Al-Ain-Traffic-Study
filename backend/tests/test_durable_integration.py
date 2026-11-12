"""Trusted camera/bundle integration using fake processes, never live capture."""
from pathlib import Path
from types import SimpleNamespace
import os
import time
import unittest
from unittest.mock import patch

import test_analysis as fixtures
import test_assessment_persistence as postgres_fixtures
from study_classification.tests.test_contracts_bundle import assessment,token,provenance


class DurableSupervisorTests(unittest.TestCase):
    setUp=fixtures.AnalysisSupervisorTests.setUp
    tearDown=fixtures.AnalysisSupervisorTests.tearDown
    make_supervisor=fixtures.AnalysisSupervisorTests.make_supervisor
    make_job=fixtures.AnalysisSupervisorTests.make_job

    def prepared(self,register=lambda **context:True):
        delivered=[]
        supervisor=self.make_supervisor(study_enabled=True,study_bundle=Path('synthetic-bundle.json'),
            requested_engine='openvino',study_context_consumer=register,
            assessment_consumer=lambda event:delivered.append(event))
        supervisor.bind_study_camera(token().camera_id)
        process=fixtures.FakeProcess()
        supervisor._process=process;supervisor._session_id=token().session_id
        supervisor._desired_running=True
        self.addCleanup(supervisor.stop)
        return supervisor,process,delivered

    def ready(self,supervisor,process,*,approved=True):
        ready=fixtures.AnalysisSupervisorTests.ready_message(token().session_id,
            runtime_backend='openvino',execution_provider='OpenVINOCPU')
        ready['study_classification']={'enabled':True,'ready':True,'state':'ready',
            'reason':'bundle_verified','release_ready':approved,'bundle_id':token().bundle_id}
        bundle=SimpleNamespace(bundle_id=token().bundle_id,provenance=provenance(),
            manifest={'classifier_model_version':token().classifier_model_version,
                      'taxonomy_version':token().taxonomy_version})
        with patch('study_classification.bundle.load_bundle',return_value=bundle) as loader:
            supervisor._record_ready(process,token().session_id,ready)
        self.assertIn('expected_detector_sha256',loader.call_args.kwargs)
        self.assertIn('expected_tracker_sha256',loader.call_args.kwargs)

    def test_ready_registers_exact_trusted_context_before_accepting_assessments(self):
        contexts=[]
        supervisor,process,delivered=self.prepared(lambda **context:contexts.append(context) or True)
        self.ready(supervisor,process)
        self.assertEqual(contexts,[dict(camera_id=token().camera_id,session_id=token().session_id,
            bundle_id=token().bundle_id,classifier_model_version=token().classifier_model_version,
            taxonomy_version=token().taxonomy_version,provenance=provenance())])
        process.emit(assessment());process.stdout.finish()
        supervisor._read_messages(process,token().session_id)
        self.assertTrue(supervisor._study_handoff.drain(1))
        self.assertEqual(delivered,[assessment()])
        self.assertTrue(supervisor.snapshot()['study_classification']['persistence_context_queued'])

    def test_failed_context_queue_and_unapproved_worker_cannot_accept(self):
        for approved in (False,True):
            with self.subTest(approved=approved):
                supervisor,process,delivered=self.prepared(lambda **context:False)
                self.ready(supervisor,process,approved=approved)
                process.emit(assessment());process.stdout.finish()
                supervisor._read_messages(process,token().session_id)
                self.assertEqual(delivered,[])
                status=supervisor.snapshot()['study_classification']
                self.assertFalse(status['ready'])
                self.assertFalse(status['persistence_context_queued'])

    def test_rebinding_running_session_rejected_and_wrong_worker_fenced(self):
        supervisor,process,delivered=self.prepared()
        self.ready(supervisor,process)
        with self.assertRaises(ValueError):supervisor.bind_study_camera(token().camera_id)
        stale=fixtures.FakeProcess();stale.emit(assessment());stale.stdout.finish()
        supervisor._read_messages(stale,token().session_id)
        self.assertEqual(delivered,[])

    def test_stop_drains_buffered_assessment_from_owned_reader_only(self):
        import threading
        supervisor,process,delivered=self.prepared()
        self.ready(supervisor,process)
        started,resume=threading.Event(),threading.Event()
        original=process.stdout.readline
        def held_read(size=-1):
            started.set();resume.wait(1)
            return original(size)
        process.stdout.readline=held_read
        reader=threading.Thread(target=supervisor._read_messages,args=(process,token().session_id))
        supervisor._stdout_thread=reader
        reader.start();self.assertTrue(started.wait(1))
        process.emit(assessment())
        def terminate():
            process.returncode=0;process.stdout.finish();resume.set()
        process.terminate=terminate
        supervisor.stop()
        self.assertEqual(delivered,[assessment()])
        self.assertFalse(supervisor.snapshot()['desired_running'])
        self.assertIsNone(supervisor.snapshot()['session_id'])
        self.assertFalse(supervisor.snapshot()['study_classification']['persistence_context_queued'])


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'),'explicit isolated PostgreSQL required')
class DurableVerticalPostgresTests(unittest.TestCase):
    make_supervisor=fixtures.AnalysisSupervisorTests.make_supervisor
    make_job=fixtures.AnalysisSupervisorTests.make_job

    def setUp(self):
        fixtures.AnalysisSupervisorTests.setUp(self)
        self.addCleanup(fixtures.AnalysisSupervisorTests.tearDown,self)
        postgres_fixtures.AssessmentPostgresTests.setUp(self)
        self.addCleanup(postgres_fixtures.AssessmentPostgresTests.tearDown,self)

    def test_fake_worker_to_real_postgres_and_paginated_read_api(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from sqlalchemy import select
        from traffic_api.models import VehicleTrack
        from traffic_api.registry import create_registry_router
        from traffic_api.tracking import TrackPersistence
        import threading
        # The fixture has a real registered camera and a pinned detector ID.
        # Bypass capture preparation; no video source or model is opened.
        capture=TrackPersistence(SimpleNamespace(),self.factory,writer=self.writer)
        capture._camera_id=self.camera
        self.writer.open()
        high,context=postgres_fixtures.fixture(self.camera,self.sid,self.bundle,revision=10)
        low,_=postgres_fixtures.fixture(self.camera,self.sid,self.bundle,revision=1)
        supervisor=self.make_supervisor(study_enabled=True,study_bundle=Path('fixture.json'),
            study_camera_id=str(self.camera),requested_engine='openvino',
            study_context_consumer=capture.register_assessment_context,
            assessment_consumer=capture.submit_assessment,frame_consumer=capture.submit_frame,
            session_consumer=capture.end_session)
        process=fixtures.FakeProcess()
        supervisor._process=process;supervisor._session_id=str(self.sid);supervisor._desired_running=True
        self.addCleanup(supervisor.stop)
        ready=fixtures.AnalysisSupervisorTests.ready_message(str(self.sid),runtime_backend='openvino',
            execution_provider='OpenVINOCPU')
        ready['study_classification']={'enabled':True,'ready':True,'state':'ready','reason':'bundle_verified',
            'release_ready':True,'bundle_id':str(self.bundle)}
        bundle=SimpleNamespace(bundle_id=str(self.bundle),provenance=context['provenance'],
            manifest={'classifier_model_version':context['classifier_model_version'],
                      'taxonomy_version':context['taxonomy_version']})
        with patch('study_classification.bundle.load_bundle',return_value=bundle):
            supervisor._record_ready(process,str(self.sid),ready)
        process.emit(high)
        process.emit(fixtures.AnalysisSupervisorTests.frame_message(str(self.sid),10,
            timestamp='2026-11-08T10:00:00Z',objects=[{'track_id':7,'label':'car','confidence':.9,'box':[.1,.1,.9,.9]}]))
        process.emit(low);process.stdout.finish()
        supervisor._read_messages(process,str(self.sid))
        self.assertTrue(supervisor._study_handoff.drain(1))
        deadline=time.monotonic()+4
        while time.monotonic()<deadline:
            status=self.writer.snapshot()['assessments']
            if status.get('postgres_persisted')==2 and status.get('attached_count')==2:break
            time.sleep(.01)
        self.assertEqual(status['postgres_persisted'],2)
        self.assertEqual(status['attached_count'],2)
        with self.factory() as db:
            saved=db.scalar(select(VehicleTrack))
            self.assertEqual(saved.observed_label,'car')
            self.assertEqual(saved.vehicle_class_code,'CAR')
            track_id=str(saved.id)
        app=FastAPI()
        app.include_router(create_registry_router(session_factory=self.factory,require_control=lambda:None,
            action_lock=threading.RLock(),pipeline_running=lambda:False,stream_path='test',
            persistence_status=self.writer.snapshot))
        with TestClient(app) as client:
            response=client.get('/api/tracks',params={'camera_id':str(self.camera)})
            self.assertEqual(response.status_code,200,response.text)
            item,=response.json()['items']
            self.assertEqual(item['observed_label'],'car')
            self.assertEqual(item['study_assessment']['assessment_revision'],10)
            self.assertEqual(item['study_assessment']['study_class'],'LV')
            history=client.get(f'/api/tracks/{track_id}/assessments',params={'limit':1})
            self.assertEqual(history.status_code,200,history.text)
            self.assertEqual(history.json()['items'],[high])
            older=client.get(f'/api/tracks/{track_id}/assessments',params={
                'before_revision':history.json()['next_before_revision']})
            self.assertEqual(older.json()['items'],[low])
            self.assertEqual(client.get(f'/api/tracks/{track_id}/assessments?limit=0').status_code,422)
