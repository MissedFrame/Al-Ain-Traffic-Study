"""Capacity mechanics on generated fixtures; optional real PG uses owned schemas only."""
from contextlib import contextmanager
from datetime import datetime,timezone,timedelta
import csv
import json
import os
from pathlib import Path
import tempfile
import time
import tracemalloc
import unittest
from unittest.mock import patch
from uuid import UUID,uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import insert,select,text,func
from openpyxl import load_workbook

from postgres_test_helper import isolated_postgres_schema
from test_turning_engine import config as turning_config
from test_passage_engine import config as passage_config
from traffic_api.models import (Site,Camera,ModelVersion,VehicleClass,VehicleTrack,AnalysisSession,
    CountingLine,PassageSession,PassageEvent,TurningConfiguration,TurningSession,TurningEvent)
from traffic_api.passage_engine import config_sha256 as passage_hash,context_sha256
from traffic_api.turning_engine import config_sha256 as turning_hash
from traffic_api.study_api import create_study_router
from traffic_api.study_snapshot import snapshot_events
from traffic_api.study_store import StudyStore
from study_tools.contracts import new_study,canonical
from study_tools.reporting import build_package
from study_tools.spool import file_hash,SpoolReader

STAMP=datetime(2026,11,10,7,tzinfo=timezone.utc)


class RecoveryCapacityTests(unittest.TestCase):
    def test_above_64mib_and_100files_streamed_copy_restore_readback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);store=StudyStore(root);study=new_study('Generated recovery mechanics','No field evidence')
            store.create(study);package=store.directory(study['study_id'])/'packages'/str(uuid4());package.mkdir(parents=True)
            big=package/'generated.bin'
            with big.open('wb') as handle:
                for _ in range(65):handle.write(b'G'*1024*1024)
                handle.flush();os.fsync(handle.fileno())
            files=[{'name':big.name,'bytes':big.stat().st_size,'sha256':file_hash(big)}]
            for i in range(101):
                path=package/f'part-{i:04d}.csv';path.write_bytes(b'generated\n')
                files.append({'name':path.name,'bytes':path.stat().st_size,'sha256':file_hash(path)})
            (package/'manifest.json').write_bytes(canonical({'files':files}))
            with patch.object(Path,'read_bytes',side_effect=AssertionError('Recovery must stream data reads')):
                result=store.rehearse_recovery(study['study_id'])
            self.assertEqual(result['state'],'passed');self.assertEqual(len(result['files']),104)
            self.assertFalse(result['postgres_restored']);self.assertFalse(result['host_recovery_accepted'])
            before=store.read(study['study_id']);runs=list((store.directory(study['study_id'])/'recovery').iterdir())
            with patch('study_tools.spool.disk_preflight',side_effect=OSError('injected disk shortage')):
                with self.assertRaises(OSError):store.rehearse_recovery(study['study_id'])
            self.assertEqual(store.read(study['study_id']),before)
            self.assertEqual(list((store.directory(study['study_id'])/'recovery').iterdir()),runs)


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'),'explicit isolated PostgreSQL test URL required')
class PostgresCapacityTests(unittest.TestCase):
    def setUp(self):
        self.scope=isolated_postgres_schema();self.schema,self.engine,self.sessions=self.scope.__enter__()
        self.addCleanup(self.scope.__exit__,None,None,None)
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name)
        self.study=new_study('Generated SQL capacity ONLY','Owned test schema; no field evidence')
        self.study['data_kind']='synthetic';self.study['readiness_request']=None
        with self.sessions() as db:
            site=Site(name='Generated capacity test');model=ModelVersion(version=uuid4().hex,weights_ref='generated-no-inference',license_id='test',settings={})
            db.add_all([site,model,VehicleClass(code='CAR',label='Generated car')]);db.flush()
            camera=Camera(site_id=site.id,name='Generated SQL only',media_path='capacity-no-media');db.add(camera);db.flush()
            pc=passage_config();tc=turning_config()
            line=CountingLine(camera_id=camera.id,name='Generated line',version=1,config=pc,config_sha256=passage_hash(pc))
            turning=TurningConfiguration(camera_id=camera.id,name='Generated routes',version=1,config=tc,config_sha256=turning_hash(tc))
            db.add_all([line,turning]);db.flush()
            session=AnalysisSession(id=uuid4(),camera_id=camera.id,model_version_id=model.id,started_at=STAMP)
            db.add(session);db.flush()
            context={'version':1,'lines':[{'id':str(line.id),'config':pc,'config_sha256':line.config_sha256}]}
            db.add_all([PassageSession(session_id=session.id,context=context,context_sha256=context_sha256(context)),
                TurningSession(session_id=session.id,camera_id=camera.id,configuration_id=turning.id,config=tc,config_sha256=turning.config_sha256,timezone_name='Asia/Dubai')]);db.flush()
            track=VehicleTrack(camera_id=camera.id,session_id=session.id,source_track_id=1,model_version_id=model.id,vehicle_class_code='CAR',observed_label='car',started_at=STAMP)
            db.add(track);db.flush()
            self.camera,self.sid,self.track,self.line,self.turning=camera.id,session.id,track.id,line.id,turning.id
            self.context_hash=context_sha256(context);self.turning_hash=turning.config_sha256
            db.commit()
        self.study['source_selection']={'camera_ids':[str(self.camera)],'start':STAMP.replace(hour=0).isoformat(),'end':(STAMP.replace(hour=0)+timedelta(days=1)).isoformat()}

    def population(self,n):
        with self.sessions() as db:
            for start in range(1,n+1,512):
                passages=[];turns=[]
                for i in range(start,min(start+512,n+1)):
                    at=STAMP+timedelta(seconds=i)
                    passages.append(self.passage(i,at))
                    turns.append({'id':UUID(int=100000000+i),'camera_id':self.camera,'session_id':self.sid,'configuration_id':self.turning,
                        'track_id':self.track,'source_track_id':1,'occurrence_index':i,'from_approach':'north','to_approach':'south','turn':'through','observed_label':'car',
                        'entered_at':at,'exited_at':at+timedelta(seconds=.5),'entry_frame_before':0,'entry_frame_after':1,'exit_frame_before':1,'exit_frame_after':2,'config_sha256':self.turning_hash})
                db.execute(insert(PassageEvent),passages);db.execute(insert(TurningEvent),turns)
            db.commit()

    def passage(self,i,at):
        return {'id':UUID(int=i),'camera_id':self.camera,'session_id':self.sid,'line_id':self.line,'track_id':self.track,'source_track_id':1,
            'crossing_index':i,'direction':'negative_to_positive','crossed_at':at,'frame_before':0,'frame_after':1,'observed_label':'car','context_sha256':self.context_hash}

    def test_generated_population_actual_sql_api_export_and_download(self):
        n=int(os.environ.get('CAPACITY_ROWS','10001'));self.population(n)
        app=FastAPI();app.include_router(create_study_router(project_root=self.root,require_control=lambda:None,session_factory=self.sessions))
        tracemalloc.start();started=time.perf_counter()
        with TestClient(app,client=('127.0.0.1',50000)) as client:
            self.assertEqual(client.post('/api/studies',json=self.study).status_code,200)
            url='/api/studies/'+self.study['study_id']
            response=client.post(url+'/evaluate',json={});self.assertEqual(response.status_code,200,response.text)
            evaluation=response.json()['evaluation'];descriptor=evaluation['snapshot']
            self.assertEqual(descriptor['counts'],{'events':n,'turning_events':n,'assessments':0,'speed_measurements':0,'speed_timing_diagnostics':0})
            self.assertFalse(set(descriptor)&{'events','turning_events','assessments','turning_analysis'})
            self.assertNotIn('passage_coverage_buckets',descriptor['provenance'])
            self.assertLess(len(response.content),64000)
            reader=SpoolReader(self.root,self.study,descriptor)
            for kind,offset in [('events',0),('turning_events',100000000)]:
                for i,row in enumerate(reader.rows(kind),1):
                    self.assertEqual(row['id'],str(UUID(int=i+offset)));self.assertIsNone(row['study_class'])
                self.assertEqual(i,n)
            package=client.post(url+'/package',json={});self.assertEqual(package.status_code,200,package.text)
            current,peak=tracemalloc.get_traced_memory();tracemalloc.stop()
            production_path_seconds=time.perf_counter()-started
            import ctypes
            from ctypes import wintypes
            class Counters(ctypes.Structure):
                _fields_=[('cb',wintypes.DWORD),('PageFaultCount',wintypes.DWORD),*[(name,ctypes.c_size_t) for name in
                    ('PeakWorkingSetSize','WorkingSetSize','QuotaPeakPagedPoolUsage','QuotaPagedPoolUsage','QuotaPeakNonPagedPoolUsage','QuotaNonPagedPoolUsage','PagefileUsage','PeakPagefileUsage')]]
            counters=Counters();counters.cb=ctypes.sizeof(counters)
            ctypes.windll.kernel32.GetCurrentProcess.restype=wintypes.HANDLE
            ctypes.windll.psapi.GetProcessMemoryInfo.argtypes=[wintypes.HANDLE,ctypes.POINTER(Counters),wintypes.DWORD]
            ctypes.windll.psapi.GetProcessMemoryInfo.restype=wintypes.BOOL
            handle=ctypes.windll.kernel32.GetCurrentProcess()
            if not ctypes.windll.psapi.GetProcessMemoryInfo(handle,ctypes.byref(counters),counters.cb):raise OSError('Process memory measurement failed')
            manifest=package.json()['manifest'];accounting=manifest['reconciliation']
            self.assertEqual(accounting['passages'],n);self.assertEqual(accounting['turning_total'],n)
            self.assertEqual(accounting['class_total'],n);self.assertEqual(accounting['volume_totals_by_interval'],dict.fromkeys(('15','60','1440'),n))
            downloaded_bytes=0
            for row in manifest['downloads']:
                downloaded=client.get(row['url']);self.assertEqual(downloaded.status_code,200)
                downloaded_bytes+=len(downloaded.content)
            # Independent small threshold on this same complete population exercises real large-data shards.
            sharded=build_package(self.study,evaluation,self.root/'sharded',project_root=self.root,sheet_row_limit=5000)
            for table in sharded['tables']:
                if table['name'].startswith('raw_'):
                    self.assertEqual(sum(part['rows'] for part in table['parts']),table['source_rows'])
            raw=next(table for table in sharded['tables'] if table['name']=='raw_passages')
            self.assertEqual(len(raw['parts']),(n+4999)//5000)
            actual=0
            for part in raw['parts']:
                with (self.root/'sharded'/part['name']).open(encoding='utf-8-sig',newline='') as handle:
                    for row in csv.DictReader(handle):
                        actual+=1;self.assertEqual(row['id'],str(UUID(int=actual)));self.assertEqual(row['study_class'],'')
            self.assertEqual(actual,n)
            wb=load_workbook(self.root/'sharded'/'study.xlsx',read_only=True)
            try:self.assertEqual(sum(sum(1 for _ in wb[part['sheet']].rows)-1 for part in raw['parts']),n)
            finally:wb.close()
            recovered=client.post(url+'/recovery',json={});self.assertEqual(recovered.status_code,200,recovered.text)
        result={'kind':'generated_non_field_actual_postgresql_private_schema','rows_per_population':n,'source_schema':self.schema,
            'evaluation_transport_bytes':len(response.content),'package_transport_bytes':len(package.content),'downloaded_bytes':downloaded_bytes,
            'python_tracemalloc_peak_bytes':peak,'python_tracemalloc_current_bytes':current,'elapsed_seconds':time.perf_counter()-started,
            'production_snapshot_and_package_seconds':production_path_seconds,'process_peak_working_set_bytes':counters.PeakWorkingSetSize,
            'reconciliation':accounting,'download_files':len(manifest['downloads']),'snapshot':descriptor,
            'production_sheet_data_limit':1048575,'injected_sheet_data_limit':5000,'raw_csv_parts':raw['parts'],
            'field_acceptance':False,'memory_limitations':'tracemalloc covers API creation/evaluation/package and spool ID checks only; excludes native allocations and PostgreSQL. Windows process peak includes interpreter/modules/fixture setup and native allocations up to package completion. Other verification follows measurement.'}
        evidence=os.environ.get('CAPACITY_EVIDENCE')
        if evidence:Path(evidence).write_bytes(canonical(result))

    def test_repeatable_read_source_mutation_excluded_and_explicit_rollback(self):
        self.population(3);statements=[];rollbacks=[];mutated=[];observed={}
        @contextmanager
        def factory():
            with self.sessions() as db:
                class Proxy:
                    def scalar(inner,statement,*args,**kwargs):return db.scalar(statement,*args,**kwargs)
                    def execute(inner,statement,*args,**kwargs):
                        statements.append(str(statement));result=db.execute(statement,*args,**kwargs)
                        if not mutated and str(statement).startswith('SELECT cameras.id, cameras.site_id'):
                            mutated.append(True)
                            observed['isolation']=db.scalar(text('SHOW transaction_isolation'))
                            observed['readonly']=db.scalar(text('SHOW transaction_read_only'))
                            with self.sessions() as writer:
                                writer.execute(insert(PassageEvent),[self.passage(4,STAMP+timedelta(seconds=4))]);writer.commit()
                        return result
                    def rollback(inner):rollbacks.append(True);db.rollback()
                yield Proxy()
        snapshot=snapshot_events(self.study,factory,project_root=self.root)
        self.assertEqual(snapshot['counts']['events'],3);self.assertEqual(snapshot['counts']['turning_events'],3)
        self.assertEqual(observed,{'isolation':'repeatable read','readonly':'on'})
        self.assertTrue(statements[0].startswith('SET TRANSACTION'));self.assertEqual(len(rollbacks),1)
        self.assertFalse(any('LIMIT' in query for query in statements if 'passage_events' in query or 'turning_events' in query))
        with self.sessions() as db:self.assertEqual(db.scalar(select(func.count()).select_from(PassageEvent)),4)
        snapshots=list((self.root/'data'/'studies'/self.study['study_id']/'snapshots').iterdir())
        with patch('study_tools.spool.disk_preflight',side_effect=OSError('injected storage failure')):
            with self.assertRaises(OSError):snapshot_events(self.study,factory,project_root=self.root)
        self.assertEqual(list((self.root/'data'/'studies'/self.study['study_id']/'snapshots').iterdir()),snapshots)

    def test_generated_20003_operator_job_actual_sql_no_prior_evaluate(self):
        n=20003;self.population(n)
        router=create_study_router(project_root=self.root,require_control=lambda:None,session_factory=self.sessions)
        app=FastAPI();app.include_router(router);self.addCleanup(router.study_package_jobs.close)
        started=time.perf_counter();job_id=str(uuid4())
        with TestClient(app,client=('127.0.0.1',50000)) as client:
            self.assertEqual(client.post('/api/studies',json=self.study).status_code,200)
            url='/api/studies/'+self.study['study_id'];body={'expected_revision':1,'job_id':job_id}
            submitted=client.post(url+'/package-jobs',json=body);self.assertEqual(submitted.status_code,200,submitted.text)
            self.assertEqual(client.post(url+'/package-jobs',json=body).status_code,200)
            self.assertEqual(client.post(url+'/package',json={}).status_code,409)
            until=time.monotonic()+180;polls=0
            while time.monotonic()<until:
                response=client.get(url+'/package-jobs/'+job_id);self.assertEqual(response.status_code,200,response.text)
                record=response.json()['job'];polls+=1
                if record['state'] not in {'queued','running'}:break
                time.sleep(.1)
            self.assertEqual(record['state'],'completed',record)
            manifest=record['manifest'];self.assertEqual(manifest['package_id'],job_id)
            self.assertEqual(manifest['reconciliation']['passages'],n);self.assertEqual(manifest['reconciliation']['turning_total'],n)
            self.assertEqual(manifest['reconciliation']['volume_totals_by_interval'],dict.fromkeys(('15','60','1440'),n))
            for row in manifest['downloads']:self.assertEqual(client.get(row['url']).status_code,200,row['name'])
            attached=client.post(url+'/package-jobs',json=body).json()['job'];self.assertEqual(attached['manifest'],manifest)
            package=self.root/'data'/'studies'/self.study['study_id']/'packages'/job_id
            with (package/'raw_passages.csv').open(encoding='utf-8-sig',newline='') as handle:
                for i,row in enumerate(csv.DictReader(handle),1):
                    self.assertEqual(row['id'],str(UUID(int=i)));self.assertEqual(row['study_class'],'')
                self.assertEqual(i,n)
            evaluation=json.loads((package/'evaluation.json').read_text('utf-8'))
            self.assertEqual(evaluation['snapshot']['counts'],{'events':n,'turning_events':n,'assessments':0,'speed_measurements':0,'speed_timing_diagnostics':0})
            self.assertFalse(set(evaluation['snapshot'])&{'events','turning_events','assessments'})
            self.assertFalse(evaluation['field_acceptance'])
            result={'state':'actual_private_postgres_20003_operator_job_completed','generated_non_field':True,'field_acceptance':False,
                'rows_per_population':n,'submitted_bytes':len(submitted.content),'completed_response_bytes':len(response.content),
                'polls':polls,'elapsed_seconds':time.perf_counter()-started,'reconciliation':manifest['reconciliation'],
                'downloads':len(manifest['downloads']),'package_id':job_id,'input_sha256':record['input_sha256']}
            evidence=os.environ.get('CAPACITY_EVIDENCE')
            if evidence:Path(evidence).with_name('generated-pg-job-20003.json').write_bytes(canonical(result))


if __name__=='__main__':unittest.main()
