"""Job control uses actual files/OS locks/threads; fake generators are explicit."""
from pathlib import Path
import os
import tempfile
from threading import Event,Thread
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock,patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from traffic_api.study_api import create_study_router
from traffic_api.study_package_jobs import PackageJobs,PackageLease
from traffic_api import study_package_jobs as package_jobs
from traffic_api.study_store import StudyStore,StudyConflict
from study_tools.contracts import new_study,canonical,digest
from study_tools.spool import check_cancelled


class PackageJobTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name)
        self.store=StudyStore(self.root);self.study=new_study('Generated job mechanics ONLY','No field evidence');self.study['readiness_request']=None
        self.store.create(self.study);self.started=Event();self.release=Event();self.calls=[]
        def generate(document,package_id=None):
            self.calls.append((document,package_id));self.started.set()
            while not self.release.wait(.02):check_cancelled()
            check_cancelled()
            return {'package_id':package_id,'study_id':document['study_id'],'revision':document['revision'],
                'files':[],'downloads':[],'input_sha256':digest(document)}
        self.jobs=PackageJobs(self.store,generate);self.addCleanup(self.jobs.close)

    def wait(self,jobs,job_id,states={'completed','failed','interrupted'}):
        until=time.monotonic()+5
        while time.monotonic()<until:
            row=jobs.get(self.study['study_id'],job_id)
            if row['state'] in states:return row
            self.release.wait(.01)
        self.fail('Job did not reach a terminal state')

    def test_lost_response_same_id_reattach_revision_binding_and_global_admission(self):
        job_id=str(uuid4());first=self.jobs.submit(self.study['study_id'],job_id,1)
        self.assertEqual(first['state'],'queued');self.assertTrue(self.started.wait(2))
        other=PackageJobs(StudyStore(self.root),lambda *_args,**_kwargs:None);self.addCleanup(other.close)
        same=other.submit(self.study['study_id'],job_id,1);self.assertIn(same['state'],{'queued','running'})
        self.assertEqual(other.get(self.study['study_id'],job_id)['job_id'],job_id)
        with self.assertRaises(StudyConflict):other.submit(self.study['study_id'],str(uuid4()),1)
        with self.assertRaises(StudyConflict):
            with other.synchronous():self.fail('Sync route must share admission')
        changed={**self.study,'name':'Changed after frozen export'};self.store.update(self.study['study_id'],changed,1)
        self.assertEqual(other.submit(self.study['study_id'],job_id,1)['revision'],1)
        with self.assertRaises(StudyConflict):other.submit(self.study['study_id'],job_id,2)
        self.release.set();completed=self.wait(self.jobs,job_id)
        self.assertEqual(completed['state'],'completed');self.assertEqual(completed['manifest']['package_id'],job_id)
        self.assertEqual(len(self.calls),1);self.assertEqual(self.calls[0][0]['revision'],1)
        with self.assertRaises(StudyConflict):other.submit(self.study['study_id'],str(uuid4()),1)
        self.assertEqual(other.submit(self.study['study_id'],job_id,1)['manifest'],completed['manifest'])

    def test_final_status_is_published_inside_the_admission_guard(self):
        published, finish = Event(), Event()
        save = self.jobs._save

        def publish(record):
            save(record)
            if record["state"] == "completed":
                published.set()
                finish.wait(5)

        job_id = str(uuid4())
        self.release.set()
        with patch.object(self.jobs, "_save", side_effect=publish):
            self.jobs.submit(self.study["study_id"], job_id, 1)
            try:
                self.assertTrue(published.wait(5))
                unlocked = self.jobs.guard.acquire(blocking=False)
                if unlocked:
                    self.jobs.guard.release()
                self.assertFalse(unlocked)
            finally:
                finish.set()
            self.assertEqual(self.wait(self.jobs, job_id)["state"], "completed")
            with self.jobs.synchronous():
                pass

    def test_failure_and_explicit_shutdown_cancellation_are_durable(self):
        def fail(*_args,**_kwargs):raise ValueError('injected validation failure')
        self.jobs.generate=fail;job_id=str(uuid4());self.jobs.submit(self.study['study_id'],job_id,1)
        failed=self.wait(self.jobs,job_id);self.assertEqual(failed['state'],'failed');self.assertIsNone(failed['manifest'])
        self.assertIn('validation',failed['error'])
        self.jobs=PackageJobs(self.store,lambda document,package_id=None:self._cancel_generator())
        self.addCleanup(self.jobs.close);job_id=str(uuid4());self.jobs.submit(self.study['study_id'],job_id,1)
        self.assertTrue(self.started.wait(2));result=self.jobs.close(cancel=True,timeout=2)
        self.assertTrue(result['worker_stopped']);self.assertEqual(self.jobs.get(self.study['study_id'],job_id)['state'],'interrupted')
        self.assertFalse((self.store.directory(self.study['study_id'])/'packages'/job_id).exists())

    def test_record_replacement_while_another_manager_holds_a_reader(self):
        other=PackageJobs(StudyStore(self.root),lambda *_a,**_k:None)
        self.addCleanup(other.close)
        job_id=str(uuid4());path=self.store.directory(self.study['study_id'])/'jobs'/job_id/'job.json'
        opened=Event();release=Event();ready=Event();rows=[];errors=[];denials=[];calls=[]
        original_open=Path.open;original_replace=os.replace;original_save=self.jobs._save
        def fail(*_a,**_k):
            calls.append(1);raise ValueError('injected validation failure')
        self.jobs.generate=fail
        class HeldReader:
            def __init__(self,handle):self.handle=handle
            def __enter__(self):
                self.handle.__enter__();opened.set()
                if not release.wait(5):
                    self.handle.close();raise TimeoutError('Reader overlap was not released')
                return self.handle
            def __exit__(self,*args):return self.handle.__exit__(*args)
        def observe_open(file,*args,**kwargs):
            handle=original_open(file,*args,**kwargs)
            mode=args[0] if args else kwargs.get('mode','r')
            if file==path and mode=='r':return HeldReader(handle)
            return handle
        def observe_replace(source,destination,*args,**kwargs):
            try:return original_replace(source,destination,*args,**kwargs)
            except PermissionError as error:
                if destination==path:denials.append(getattr(error,'winerror',None))
                raise
            finally:
                if destination==path and ready.is_set():release.set()
        def observe_save(record):
            if record['state']=='running':
                ready.set()
                if not opened.wait(5):raise TimeoutError('Reader did not reach overlap')
            return original_save(record)
        def read():
            try:rows.append(other._read(path))
            except BaseException as error:errors.append(error)
        with patch.object(Path,'open',new=observe_open), \
                patch('os.replace',new=observe_replace), \
                patch.object(self.jobs,'_save',new=observe_save):
            self.jobs.submit(self.study['study_id'],job_id,1)
            self.assertTrue(ready.wait(5),'Writer must reach its running-state save')
            reader=Thread(target=read,name='held-job-record-reader');reader.start()
            try:
                if not opened.wait(5):
                    if errors:raise errors[0]
                    self.fail('Reader must hold the real file before replacement')
                reader.join(5)
                failed=self.wait(self.jobs,job_id)
            finally:
                release.set();reader.join(5)
            self.assertFalse(reader.is_alive())
        if errors:raise errors[0]
        self.assertEqual([row['state'] for row in rows],['queued'])
        self.assertEqual(failed['state'],'failed');self.assertIsNone(failed['manifest'])
        self.assertIn('validation',failed['error'])
        self.assertEqual(calls,[1],'Publication retries must not rerun generation')
        if os.name=='nt':
            self.assertTrue(denials,'The held Windows reader must cause an actual replace denial')
            self.assertIn(denials[0],(5,32,33))
        self.assertEqual(list(path.parent.glob('.*.partial')),[])

    def test_publication_retry_only_for_recognized_windows_denials(self):
        path=self.store.directory(self.study['study_id'])/'record.json'
        for platform,code in [('posix',5),('nt',None),('nt',2)]:
            with self.subTest(platform=platform,winerror=code):
                error=PermissionError('injected publication denial');error.winerror=code
                replace=Mock(side_effect=error)
                with patch.object(package_jobs,'os',SimpleNamespace(name=platform,replace=replace)), \
                        patch.object(package_jobs,'sleep') as pause:
                    with self.assertRaises(PermissionError) as raised:self.jobs._write(path,{'state':'queued'})
                self.assertIs(raised.exception,error);self.assertEqual(replace.call_count,1)
                pause.assert_not_called();self.assertFalse(path.exists())
                self.assertEqual(list(path.parent.glob('.*.partial')),[])
        error=OSError('injected non-permission failure')
        with patch.object(package_jobs,'os',SimpleNamespace(name='nt',replace=Mock(side_effect=error))), \
                patch.object(package_jobs,'sleep') as pause:
            with self.assertRaises(OSError) as raised:self.jobs._write(path,{'state':'queued'})
        self.assertIs(raised.exception,error);pause.assert_not_called()
        self.assertEqual(list(path.parent.glob('.*.partial')),[])

    def test_publication_retry_deadline_preserves_error_and_cleans_temporary(self):
        path=self.store.directory(self.study['study_id'])/'record.json'
        error=PermissionError('injected persistent denial');error.winerror=32
        replace=Mock(side_effect=error)
        with patch.object(package_jobs,'os',SimpleNamespace(name='nt',replace=replace)), \
                patch.object(package_jobs,'monotonic',side_effect=[10.,10.25,10.26,10.5]), \
                patch.object(package_jobs,'sleep') as pause, \
                patch.object(package_jobs,'durable_json',wraps=package_jobs.durable_json) as serialize:
            with self.assertRaises(PermissionError) as raised:self.jobs._write(path,{'state':'queued'})
        self.assertIs(raised.exception,error);self.assertEqual(replace.call_count,2)
        serialize.assert_called_once();pause.assert_called_once_with(.01)
        self.assertFalse(path.exists());self.assertEqual(list(path.parent.glob('.*.partial')),[])

    def test_publication_retry_oversleep_does_not_start_another_replace(self):
        path=self.store.directory(self.study['study_id'])/'record.json'
        error=PermissionError('injected sharing denial');error.winerror=32
        replace=Mock(side_effect=error)
        with patch.object(package_jobs,'os',SimpleNamespace(name='nt',replace=replace)), \
                patch.object(package_jobs,'monotonic',side_effect=[10.,10.1,10.6]), \
                patch.object(package_jobs,'sleep') as pause:
            with self.assertRaises(PermissionError) as raised:self.jobs._write(path,{'state':'queued'})
        self.assertIs(raised.exception,error);replace.assert_called_once()
        pause.assert_called_once_with(.01)
        self.assertFalse(path.exists());self.assertEqual(list(path.parent.glob('.*.partial')),[])

    def test_recognized_publication_retry_reuses_the_same_serialized_bytes(self):
        path=self.store.directory(self.study['study_id'])/'record.json'
        original_replace=os.replace
        for code in (5,32,33):
            with self.subTest(winerror=code):
                error=PermissionError('injected transient denial');error.winerror=code
                targets=[]
                def replace(source,destination):
                    targets.append((source,destination))
                    if len(targets)==1:raise error
                    return original_replace(source,destination)
                with patch.object(package_jobs,'os',SimpleNamespace(name='nt',replace=replace)), \
                        patch.object(package_jobs,'monotonic',side_effect=[10.,10.1,10.11]), \
                        patch.object(package_jobs,'sleep') as pause, \
                        patch.object(package_jobs,'durable_json',wraps=package_jobs.durable_json) as serialize:
                    self.jobs._write(path,{'state':'running','attempt':code})
                self.assertEqual(len(targets),2);self.assertEqual(targets[0],targets[1])
                serialize.assert_called_once();pause.assert_called_once_with(.01)
                self.assertEqual(self.jobs._read(path),{'state':'running','attempt':code})
                self.assertEqual(list(path.parent.glob('.*.partial')),[])

    def _cancel_generator(self):
        self.started.set()
        while True:
            check_cancelled();self.release.wait(.02)

    def test_restart_orphan_is_interrupted_never_automatically_rerun(self):
        self.release.set();job_id=str(uuid4());self.jobs.submit(self.study['study_id'],job_id,1)
        completed=self.wait(self.jobs,job_id)
        completed.update(state='running',manifest=None);self.jobs._save(completed)
        restarted=PackageJobs(StudyStore(self.root),lambda *_a,**_k:self.fail('Never automatically rerun'))
        self.addCleanup(restarted.close)
        record=restarted.get(self.study['study_id'],job_id)
        self.assertEqual(record['state'],'interrupted');self.assertIsNone(record['manifest'])
        self.assertEqual(restarted.submit(self.study['study_id'],job_id,1)['state'],'interrupted')

    def test_http_controls_shape_stale_busy_get_reattach_and_completed_manifest(self):
        router=create_study_router(project_root=self.root,require_control=lambda:None)
        self.addCleanup(router.study_package_jobs.close)
        router.study_package_jobs.generate=self.jobs.generate
        app=FastAPI();app.include_router(router)
        with TestClient(app,client=('127.0.0.1',50000)) as client:
            url='/api/studies/'+self.study['study_id']+'/package-jobs';job_id=str(uuid4())
            self.assertEqual(client.post(url,json={'job_id':job_id,'expected_revision':2}).status_code,409)
            self.assertEqual(client.post(url,json={'job_id':'../bad','expected_revision':1}).status_code,422)
            self.assertEqual(client.post(url,json={'job_id':job_id,'expected_revision':1,'extra':1}).status_code,422)
            response=client.post(url,json={'job_id':job_id,'expected_revision':1});self.assertEqual(response.status_code,200,response.text)
            self.assertTrue(self.started.wait(2))
            recovered=client.get(url+'/'+job_id);self.assertEqual(recovered.status_code,200,recovered.text)
            self.assertEqual(recovered.headers['cache-control'],'no-store')
            self.assertEqual(client.post(url,json={'job_id':job_id,'expected_revision':1}).status_code,200)
            self.assertEqual(client.post(url,json={'job_id':str(uuid4()),'expected_revision':1}).status_code,409)
            self.assertEqual(client.post('/api/studies/'+self.study['study_id']+'/package',json={}).status_code,409)
            self.release.set();self.wait(router.study_package_jobs,job_id)
            record=client.get(url+'/'+job_id).json()['job'];self.assertEqual(record['state'],'completed')
            self.assertEqual(record['manifest']['package_id'],job_id)
            self.assertEqual(client.get(url+'/'+str(uuid4())).status_code,404)
        with TestClient(app,client=('10.0.0.5',50000)) as client:
            self.assertEqual(client.get(url+'/'+job_id).status_code,403)


if __name__=='__main__':unittest.main()
