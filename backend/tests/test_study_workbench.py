"""Draft-store, HTTP, calibrated mechanics and evidence boundaries."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from study_tools.contracts import new_study, canonical
from traffic_api.main import require_camera_control
from traffic_api.study_api import create_study_router
from traffic_api.study_recording import compute_recording, record_local_file, probe_media
from traffic_api.study_speed import compute_speed
from traffic_api.study_store import StudyStore, StudyConflict
from traffic_api.study_snapshot import snapshot_events

T = datetime(2026,11,10,4,tzinfo=timezone.utc)


class StudyFixture(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.document = new_study('Synthetic mechanism','Test site')
        self.document['data_kind'] = 'synthetic'
        self.document['readiness_request'] = None
        self.store = StudyStore(self.root)

    def client(self,host='127.0.0.1'):
        app = FastAPI()
        app.include_router(create_study_router(project_root=self.root,require_control=require_camera_control))
        return TestClient(app,client=(host,50000))


class StudyTests(StudyFixture):
    def test_matching_turn_labels_stay_with_their_camera_and_configuration(self):
        from study_tools.spool import Summaries
        from study_tools.reporting import _diagram, _turning_sources
        from xml.etree import ElementTree
        summary = Summaries(':memory:', 'Asia/Dubai')
        self.addCleanup(summary.close)
        for camera, config in [('A', '1'), ('B', '2'), ('B', '3'), ('A', '1')]:
            summary.turn(dict(camera_id=camera, configuration_id=config, route='north:left:east',
                              occurred_at='2026-01-01T08:00:00Z', from_approach='north',
                              to_approach='east', turn='left', observed_label='car'))
        rows = summary.tables()['turning_summary']
        self.assertEqual([(r['camera_id'], r['configuration_id'], r['observed_turning_events']) for r in rows],
                         [('A', '1', 2), ('B', '2', 1), ('B', '3', 1)])
        self.assertEqual(len(list(_turning_sources(rows))), 3)
        diagram = self.root / 'turns.svg'
        _diagram(diagram, rows)
        svg = ElementTree.parse(diagram).getroot()
        self.assertEqual(len(svg.findall(".//*[@data-route='north:left:east']")), 3)

    def test_create_reload_revision_conflict_and_no_lost_update(self):
        saved = self.store.create(self.document)
        self.assertEqual(StudyStore(self.root).read(saved['study_id']),self.document)
        with self.assertRaises(StudyConflict):self.store.create(self.document)
        saved['name'] = 'Changed'
        revised = self.store.update(saved['study_id'],saved,1)
        self.assertEqual(revised['revision'],2)
        with self.assertRaises(StudyConflict):self.store.update(saved['study_id'],saved,1)
        self.assertEqual(self.store.read(saved['study_id'])['name'],'Changed')

    def test_concurrent_writers_one_revision_wins(self):
        self.store.create(self.document)
        def attempt(index):
            doc = deepcopy(self.document);doc['name']=str(index)
            try:return self.store.update(doc['study_id'],doc,1)['revision']
            except StudyConflict:return 'conflict'
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt,[1,2]))
        self.assertCountEqual(results,[2,'conflict'])
        self.assertEqual(self.store.read(self.document['study_id'])['revision'],2)

    def test_replace_failure_preserves_old_complete_revision(self):
        self.store.create(self.document)
        with patch('traffic_api.study_store.os.replace',side_effect=OSError('injected disk failure')):
            with self.assertRaises(OSError):self.store.update(self.document['study_id'],self.document,1)
        self.assertEqual(self.store.read(self.document['study_id'])['revision'],1)
        self.assertFalse(list(self.store.directory(self.document['study_id']).glob('*.tmp')))

    def test_store_identity_unknown_extra_and_nonfinite_rejected(self):
        for value in ('../outside','not-a-uuid',str(uuid4()).upper()):
            with self.assertRaises(ValueError):self.store.read(value)
        for changes in ({'admin':True},{'revision':True},{'schema_version':2}):
            with self.assertRaises(ValueError):self.store.create({**self.document,**changes})
        invalid = deepcopy(self.document);invalid['speed_samples']=[{'id':'x','value':float('nan')}]
        with self.assertRaises(ValueError):self.store.create(invalid)

    def test_http_controls_and_read_guards(self):
        with self.client() as client:
            self.assertEqual(client.post('/api/studies',json=self.document,headers={'Origin':'https://evil.test'}).status_code,403)
            self.assertEqual(client.post('/api/studies',content='{}',headers={'Content-Type':'text/plain'}).status_code,415)
            self.assertEqual(client.get('/api/studies',headers={'Origin':'https://evil.test'}).status_code,403)
        with self.client('192.0.2.1') as remote:
            self.assertEqual(remote.post('/api/studies',json=self.document).status_code,403)
            self.assertEqual(remote.get('/api/studies').status_code,403)

    def test_http_duplicate_nonfinite_large_and_wrong_fields(self):
        with self.client() as client:
            for content in ('{"name":1,"name":2}','{"x":NaN}','[]'):
                self.assertEqual(client.post('/api/studies',content=content,headers={'Content-Type':'application/json'}).status_code,422)
            self.assertEqual(client.post('/api/studies',content=b' '*(4*1024*1024+1),headers={'Content-Type':'application/json'}).status_code,413)
            client.post('/api/studies',json=self.document)
            url = '/api/studies/'+self.document['study_id']
            self.assertEqual(client.put(url,json={'study':self.document}).status_code,422)
            self.assertEqual(client.put(url,json={'expected_revision':1,'study':self.document}).json()['study']['revision'],2)
            self.assertEqual(client.put(url,json={'expected_revision':1,'study':self.document}).status_code,409)
            self.assertEqual(client.post(url+'/evaluate',json={'unsafe':True}).status_code,422)

    def test_http_end_to_end_empty_draft_package_recovery_and_allowlisted_download(self):
        with self.client() as client:
            response = client.post('/api/studies',json=self.document)
            self.assertEqual(response.status_code,200,response.text)
            url = '/api/studies/'+self.document['study_id']
            evaluation = client.post(url+'/evaluate',json={}).json()['evaluation']
            self.assertFalse(evaluation['field_acceptance'])
            self.assertEqual(evaluation['snapshot']['provenance']['state'],'blocked')
            self.assertIsNone(evaluation['speed']['mean_kmh'])
            packaged = client.post(url+'/package',json={})
            self.assertEqual(packaged.status_code,200,packaged.text)
            manifest = packaged.json()['manifest']
            self.assertFalse(manifest['field_acceptance'])
            pdf = next(row for row in manifest['downloads'] if row['name']=='report.pdf')
            self.assertTrue(client.get(pdf['url']).content.startswith(b'%PDF'))
            missing = client.get(url+'/files/'+manifest['package_id']+'/study-private.env')
            self.assertEqual(missing.status_code,404)
            recovery = client.post(url+'/recovery',json={})
            self.assertEqual(recovery.status_code,200,recovery.text)
            self.assertEqual(recovery.json()['recovery']['state'],'passed')
            self.assertGreater(len(recovery.json()['recovery']['files']),2)
            again = client.post(url+'/evaluate',json={}).json()['evaluation']
            self.assertTrue(again['preflight']['recovery_exercise']['matches_current_revision'])

    def test_download_modified_artifact_rejected(self):
        with self.client() as client:
            client.post('/api/studies',json=self.document)
            url='/api/studies/'+self.document['study_id']
            manifest=client.post(url+'/package',json={}).json()['manifest']
            row=next(row for row in manifest['downloads'] if row['name']=='report.pdf')
            path=self.store.directory(self.document['study_id'])/'packages'/manifest['package_id']/'report.pdf'
            path.write_bytes(b'modified')
            self.assertEqual(client.get(row['url']).status_code,409)

    def test_http_recording_restricts_source_stale_and_invalid_duration(self):
        with self.client() as client:
            client.post('/api/studies',json=self.document)
            url='/api/studies/'+self.document['study_id']+'/recording'
            body={'expected_revision':1,'source':'C:/private.mp4','started_at':T.isoformat(),'duration_seconds':1}
            self.assertEqual(client.post(url,json=body).status_code,422)
            self.assertEqual(client.post(url,json={**body,'expected_revision':2}).status_code,409)
            self.assertEqual(client.post(url,json={**body,'source':'data/footage/../outside.mp4'}).status_code,422)
            self.assertEqual(self.store.read(self.document['study_id'])['revision'],1)

    def test_missing_selection_never_queries_all_cameras(self):
        def fail():raise AssertionError('Must not open any DB session')
        result=snapshot_events(self.document,fail)
        self.assertFalse(result['provenance']['authoritative'])
        self.assertEqual(result['events'],[])

    def test_excessive_source_window_rejected_before_database_access(self):
        def fail():raise AssertionError('Oversized window must not open database')
        self.document['source_selection']={'camera_ids':[str(uuid4())],
            'start':T.isoformat(),'end':(T+timedelta(days=32)).isoformat()}
        with self.assertRaisesRegex(ValueError,'31 days'):snapshot_events(self.document,fail)

    def test_recovery_is_revision_bound_and_does_not_replace_live_draft(self):
        self.store.create(self.document)
        recovered=self.store.rehearse_recovery(self.document['study_id'])
        self.assertEqual(recovered['revision'],1)
        self.assertFalse(recovered['postgres_restored'])
        self.store.update(self.document['study_id'],self.document,1)
        self.assertFalse(self.store.recovery_status(self.document['study_id'])['matches_current_revision'])

    def test_recording_manifest_import_is_validated_revisioned_and_repeat_safe(self):
        (self.root/'segment.mp4').write_bytes(b'test')
        segment={'id':'retained-1','path':'segment.mp4','sha256':'a'*64,
                 'started_at':T.isoformat(),'duration_seconds':1}
        evidence={'sha256':'a'*64,'duration_seconds':1,'size_bytes':4}
        with self.client() as client:
            client.post('/api/studies',json=self.document)
            url='/api/studies/'+self.document['study_id']+'/recording-manifest'
            body={'expected_revision':1,'manifest_ref':'data/recorder/state.json'}
            with patch('traffic_api.study_recorder.read_manifest_segments',return_value={'recording_segments':[segment]}),\
                 patch('traffic_api.study_recording.probe_media',return_value=evidence):
                response=client.post(url,json=body)
                self.assertEqual(response.status_code,200,response.text)
                self.assertEqual(response.json()['imported_segments'],1)
                self.assertEqual(response.json()['study']['revision'],2)
                self.assertEqual(client.post(url,json=body).status_code,409)
                repeated=client.post(url,json={**body,'expected_revision':2})
                self.assertEqual(repeated.json()['imported_segments'],0)
                self.assertEqual(repeated.json()['study']['revision'],2)
            with patch('traffic_api.study_recorder.read_manifest_segments',return_value={'recording_segments':[segment]}),\
                 patch('traffic_api.study_recording.probe_media',return_value={**evidence,'sha256':'b'*64}):
                self.assertEqual(client.post(url,json={**body,'expected_revision':2}).status_code,422)
            self.assertEqual(self.store.read(self.document['study_id'])['revision'],2)


class RecordingTests(StudyFixture):
    def test_recording_union_gaps_overlaps_and_unknown_acceptance(self):
        self.document['survey'].update(start=T.isoformat(),end=(T+timedelta(seconds=10)).isoformat())
        for index,offset in enumerate((0,3)):
            path=self.root/f'{index}.mp4';path.write_bytes(b'test')
            self.document['recording_segments'].append({'id':str(index),'path':path.name,'sha256':'a'*64,
                'started_at':(T+timedelta(seconds=offset)).isoformat(),'duration_seconds':4})
        evidence={'sha256':'a'*64,'duration_seconds':4,'size_bytes':100}
        with patch('traffic_api.study_recording.probe_media',return_value=evidence):
            result=compute_recording(self.document,self.root)
        self.assertEqual(result['retained_seconds'],7)
        self.assertEqual(result['overlap_seconds'],1)
        self.assertEqual(result['gaps'][0]['seconds'],3)
        self.assertFalse(result['continuous_72h'])
        self.assertFalse(result['field_accepted'])

    def test_modified_missing_or_declared_fake_media_never_adds_coverage(self):
        (self.root/'test.mp4').write_bytes(b'test')
        self.document['recording_segments']=[{'id':'1','path':'test.mp4','sha256':'b'*64,'started_at':T.isoformat(),'duration_seconds':7200}]
        with patch('traffic_api.study_recording.probe_media',return_value={'sha256':'a'*64,'duration_seconds':1,'size_bytes':1}):
            result=compute_recording(self.document,self.root)
        self.assertEqual(result['retained_seconds'],0)
        self.assertEqual(len(result['invalid_segments']),1)
        self.document['recording_segments'][0]['path']='../outside.mp4'
        self.assertEqual(compute_recording(self.document,self.root)['retained_seconds'],0)

    def test_recording_process_failure_cleans_partial_and_draft_unchanged(self):
        source=self.root/'source.mp4';source.write_bytes(b'not-media')
        with patch('traffic_api.study_recording.subprocess.run',side_effect=subprocess.CalledProcessError(1,'ffmpeg')):
            with self.assertRaises(ValueError):record_local_file(self.root,'source.mp4',T.isoformat(),1,study_id=self.document['study_id'])
        self.assertFalse(list(self.root.rglob('*.partial.mp4')))


class SpeedTests(StudyFixture):
    def speed_doc(self):
        (self.root/'source.jsonl').write_text('synthetic source evidence for mechanics only')
        self.document['calibrations']=[{'id':'cal1','version':1,'distance_m':10,
            'gate_a':{'start':[0.2,0],'end':[0.2,1]},'gate_b':{'start':[0.8,0],'end':[0.8,1]},
            'approved_by':None,'approved_at':None,'reference_ref':None}]
        return self.document

    def sample(self,identity,duration=1,reverse=False):
        return {'id':identity,'calibration_id':'cal1','session_id':'test-session','source_track_id':1,
            'source_ref':'source.jsonl','observations':[
                {'at':T.isoformat(),'x':1 if reverse else 0,'y':0.5},
                {'at':(T+timedelta(seconds=duration)).isoformat(),'x':0 if reverse else 1,'y':0.5}]}

    def test_known_distance_interpolated_forward_and_reverse_mean_p85(self):
        doc=self.speed_doc();doc['speed_samples']=[self.sample('one'),self.sample('two',2,True)]
        result=compute_speed(doc,self.root)
        self.assertEqual(result['n'],2)
        self.assertAlmostEqual(result['mean_kmh'],45)
        self.assertAlmostEqual(result['p85_kmh'],55.5)
        self.assertEqual([row['direction'] for row in result['samples']],['a_to_b','b_to_a'])
        self.assertFalse(result['field_accepted'])

    def test_gate_touch_exact_timestamp_not_double_counted(self):
        doc=self.speed_doc();sample=self.sample('one')
        sample['observations']=[{'at':(T+timedelta(seconds=index)).isoformat(),'x':x,'y':0.5}
            for index,x in enumerate([0,0.2,0.5,0.8,1])]
        doc['speed_samples']=[sample]
        self.assertEqual(compute_speed(doc,self.root)['n'],1)

    def test_duplicate_timestamps_repeat_crossings_missing_calibration_source_rejected(self):
        doc=self.speed_doc();samples=[]
        sample=self.sample('time');sample['observations'][1]['at']=T.isoformat();samples.append(sample)
        sample=self.sample('cal');sample['calibration_id']='missing';samples.append(sample)
        sample=self.sample('source');sample['source_ref']='../private.jsonl';samples.append(sample)
        sample=self.sample('repeat');sample['observations']=[{'at':(T+timedelta(seconds=i)).isoformat(),'x':x,'y':0.5}
            for i,x in enumerate([0,1,0,1])];samples.append(sample)
        doc['speed_samples']=samples
        result=compute_speed(doc,self.root)
        self.assertEqual(result['n'],0)
        self.assertEqual(len(result['excluded']),4)
        self.assertIsNone(result['p85_kmh'])

    def test_nan_bool_zero_distance_degenerate_gate_and_approval_pair_rejected(self):
        for changes in ({'distance_m':0},{'distance_m':True},{'distance_m':float('nan')},
                        {'gate_b':{'start':[0.2,0],'end':[0.2,1]}},{'approved_by':'operator'}):
            doc=self.speed_doc();doc['calibrations'][0].update(changes)
            with self.assertRaises(ValueError):compute_speed(doc,self.root)

    def test_same_measurement_different_ids_cannot_doubleweight_statistics(self):
        doc=self.speed_doc();one=self.sample('one');two=self.sample('two')
        doc['speed_samples']=[one,two]
        result=compute_speed(doc,self.root)
        self.assertEqual(result['n'],0)
        self.assertEqual(len(result['excluded']),2)
        self.assertTrue(all('measurement_identity' in row['reason'] for row in result['excluded']))


if __name__=='__main__':unittest.main()
