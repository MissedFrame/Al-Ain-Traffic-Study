"""Job control uses actual files/OS locks/threads; fake generators are explicit."""
from pathlib import Path
import tempfile
from threading import Event
import time
import unittest
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from traffic_api.study_api import create_study_router
from traffic_api.study_package_jobs import PackageJobs,PackageLease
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
