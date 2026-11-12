import copy
from datetime import datetime,timedelta,timezone
import hashlib,json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI,HTTPException,Request
from fastapi.testclient import TestClient
from study_tools.contracts import new_study
from traffic_api.study_speed import compute_speed
from traffic_api.study_store import StudyStore
from traffic_api.study_speed_api import create_study_speed_router
from traffic_api.study_trajectories import extract_speed_samples

SESSION='11111111-1111-4111-8111-111111111111'


def calibration():
    return {'id':'mechanics-only','version':1,'distance_m':10.,
        'gate_a':{'start':[0.,.4],'end':[1.,.4]},'gate_b':{'start':[0.,.6],'end':[1.,.6]},
        'approved_by':None,'approved_at':None,'reference_ref':None}


def frames(ys=(.2,.35,.45,.55,.65,.8,.7,.5,.3,.2)):
    result=[]
    for index,y in enumerate(ys):
        at=datetime(2026,11,11,tzinfo=timezone.utc)+timedelta(seconds=index/10)
        result.append({'type':'frame','session_id':SESSION,'frame_id':index+1,'timestamp':at.isoformat(),
            'width':100,'height':100,'source_time':{'pts':index,'time_base':'1/10','relative_seconds':index/10},
            'objects':[{'track_id':SESSION+':1','box':[.45,y-.1,.55,y],'confirmed':True}]})
    return result


class TrajectoryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.path=self.root/'trace.jsonl'
        self.write(frames())

    def write(self,rows):self.path.write_text(''.join(json.dumps(row,allow_nan=True)+'\n' for row in rows),encoding='utf-8')
    def extract(self,**kw):return extract_speed_samples(self.root,'trace.jsonl',calibration(),**kw)

    def test_confirmed_bottom_center_two_disjoint_forward_return_passages(self):
        result=self.extract();self.assertEqual(len(result['samples']),2)
        samples=result['samples'];self.assertLess(samples[0]['observations'][-1]['at'],samples[1]['observations'][0]['at'])
        self.assertAlmostEqual(samples[0]['observations'][0]['x'],.5)
        self.assertEqual(result['provenance']['frames'],10)
        speed=compute_speed({'calibrations':[calibration()],'speed_samples':samples},self.root)
        self.assertEqual(speed['n'],2);self.assertEqual([row['direction'] for row in speed['samples']],['a_to_b','b_to_a'])
        self.assertFalse(result['provenance']['field_acceptance']);self.assertFalse(result['provenance']['live_automatic_speed_producer'])

    def test_rational_nonzero_initial_pts(self):
        rows=frames()
        for row in rows:row['source_time']['pts']+=100
        self.write(rows);self.assertEqual(len(self.extract()['samples']),2)

    def test_deterministic_identity_and_hash_anchored_source(self):
        one=self.extract();two=self.extract();self.assertEqual(one,two)
        expected=hashlib.sha256(self.path.read_bytes()).hexdigest()
        self.assertEqual(one['samples'][0]['source_sha256'],expected)
        self.path.write_bytes(self.path.read_bytes()+b'\n')
        speed=compute_speed({'calibrations':[calibration()],'speed_samples':one['samples']},self.root)
        self.assertEqual(speed['n'],0);self.assertIn('SHA256',speed['excluded'][0]['reason'])

    def test_no_interpolation_across_missing_object(self):
        rows=frames()[:5];rows[3]['objects']=[];self.write(rows)
        result=self.extract();self.assertEqual(result['samples'],[])
        self.assertTrue(any(row['reason']=='incomplete_passage_missing_confirmed_observation' for row in result['excluded']))

    def test_unconfirmed_breaks_continuity(self):
        rows=frames()[:5];rows[3]['objects'][0]['confirmed']=False;self.write(rows)
        result=self.extract();self.assertEqual(result['samples'],[])
        self.assertIn({'reason':'unconfirmed_observations','count':1},result['excluded'])

    def test_invalid_finite_box_excluded_and_breaks_window(self):
        rows=frames()[:5];rows[3]['objects'][0]['box']=[-.1,.2,.3,.4];self.write(rows)
        result=self.extract();self.assertEqual(result['samples'],[])
        self.assertIn({'reason':'invalid_box_observations','count':1},result['excluded'])

    def test_frame_gap_breaks_window(self):
        rows=frames()[:5];del rows[3];self.write(rows)
        result=self.extract();self.assertEqual(result['samples'],[])
        self.assertIn({'reason':'missing_source_frames','count':1},result['excluded'])

    def test_repeated_gate_is_visible_not_guessed(self):
        self.write(frames((.2,.45,.35,.5,.65)))
        result=self.extract();self.assertEqual(result['samples'],[])
        self.assertIn({'reason':'repeated_gate_before_complete_passage','count':1},result['excluded'])

    def test_multiple_tracks_independent(self):
        rows=frames()
        for row in rows:
            obj=copy.deepcopy(row['objects'][0]);obj['track_id']=SESSION+':2';row['objects'].append(obj)
        self.write(rows);self.assertEqual(len(self.extract()['samples']),4)

    def test_naive_timestamp_rejected(self):
        rows=frames();rows[0]['timestamp']='2026-11-11T00:00:00';self.write(rows)
        with self.assertRaises(ValueError):self.extract()

    def test_nonfinite_box_rejected(self):
        rows=frames();rows[2]['objects'][0]['box'][0]=float('nan');self.write(rows)
        with self.assertRaises(ValueError):self.extract()

    def test_origin_and_relative_pts_mismatch_rejected(self):
        for mutate in (lambda row:row.update(timestamp='2026-11-11T00:00:10Z'),
                       lambda row:row['source_time'].update(relative_seconds=.9)):
            rows=frames();mutate(rows[2]);self.write(rows)
            with self.assertRaises(ValueError):self.extract()

    def test_bad_timebase_duplicate_pts_frame_and_object_rejected(self):
        mutations=[lambda rows:rows[2]['source_time'].update(time_base='0/1'),
            lambda rows:rows[2]['source_time'].update(pts=1),lambda rows:rows[2].update(frame_id=2),
            lambda rows:rows[2]['objects'].append(copy.deepcopy(rows[2]['objects'][0]))]
        for mutate in mutations:
            rows=frames();mutate(rows);self.write(rows)
            with self.assertRaises(ValueError):self.extract()

    def test_cross_session_object_rejected(self):
        rows=frames();rows[2]['objects'][0]['track_id']=str(uuid4())+':1';self.write(rows)
        with self.assertRaises(ValueError):self.extract()

    def test_session_identity_separates_windows(self):
        rows=frames()[:5]
        other=str(uuid4())
        for index,row in enumerate(rows[3:]):
            row['session_id']=other;row['objects'][0]['track_id']=other+':1';row['frame_id']=index+1
            row['source_time']['pts']=index;row['source_time']['relative_seconds']=index/10
        self.write(rows);self.assertEqual(self.extract()['samples'],[])

    def test_bounds_fail_without_partial_result(self):
        for limits in ({'max_line_bytes':10},{'max_samples':1},{'max_points_per_window':2},{'max_total_points':3}):
            with self.assertRaises(ValueError):self.extract(**limits)
        rows=frames()
        for row in rows:
            obj=copy.deepcopy(row['objects'][0]);obj['track_id']=SESSION+':2';row['objects'].append(obj)
        self.write(rows)
        with self.assertRaises(ValueError):self.extract(max_tracks=1)

    def test_path_traversal_and_wrong_extension(self):
        with self.assertRaises(ValueError):extract_speed_samples(self.root,'../trace.jsonl',calibration())
        (self.root/'trace.txt').write_bytes(self.path.read_bytes())
        with self.assertRaises(ValueError):extract_speed_samples(self.root,'trace.txt',calibration())

    def test_no_completed_crossing_is_empty_not_fabricated(self):
        self.write(frames((.1,.15,.2)))
        result=self.extract();self.assertEqual(result['samples'],[]);self.assertEqual(result['provenance']['extracted_passages'],0)

    def test_source_tamper_during_parse_rejected(self):
        from traffic_api.study_speed import _crossings
        changed=False
        def mutate(*args):
            nonlocal changed
            if not changed:
                changed=True
                with self.path.open('ab') as stream:stream.write(b' ')
            return _crossings(*args)
        with patch('traffic_api.study_trajectories._crossings',side_effect=mutate):
            with self.assertRaises(ValueError):self.extract()

    def test_active_bound_does_not_count_ended_track_history(self):
        rows=frames()
        for index,row in enumerate(rows):row['objects'][0]['track_id']=SESSION+':'+str(index+1)
        self.write(rows);self.assertEqual(self.extract(max_tracks=1)['samples'],[])

    def test_partial_session_trace_rejected(self):
        rows=frames();rows[0]['frame_id']=4;self.write(rows)
        with self.assertRaises(ValueError):self.extract()

    def test_simultaneous_intersecting_gates_not_assigned_a_direction(self):
        self.write(frames((.2,.8)))
        cal=calibration();cal['gate_a']={'start':[0.,0.],'end':[1.,1.]};cal['gate_b']={'start':[0.,1.],'end':[1.,0.]}
        result=extract_speed_samples(self.root,'trace.jsonl',cal)
        self.assertEqual(result['samples'],[])
        self.assertIn({'reason':'simultaneous_gate_crossings','count':1},result['excluded'])


class APITests(unittest.TestCase):
    setUp=TrajectoryTests.setUp
    write=TrajectoryTests.write
    def setup_client(self):
        store=StudyStore(self.root);document=new_study('Test','Site');document['calibrations']=[calibration()]
        document=store.create(document)
        def require(request:Request):
            if request.headers.get('origin')=='https://hostile.example':raise HTTPException(403,'Local only')
        app=FastAPI();app.include_router(create_study_speed_router(project_root=self.root,require_control=require))
        return store,document,TestClient(app)

    def test_import_noop_and_stale_cas(self):
        store,document,client=self.setup_client();url='/api/studies/'+document['study_id']+'/speed-observations'
        payload={'expected_revision':1,'trace_ref':'trace.jsonl','calibration_id':'mechanics-only'}
        response=client.post(url,json=payload);self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.json()['imported_samples'],2);self.assertEqual(response.json()['study']['revision'],2)
        self.assertEqual(client.post(url,json=payload).status_code,409)
        payload['expected_revision']=2;response=client.post(url,json=payload)
        self.assertEqual(response.status_code,200,response.text);self.assertEqual(response.json()['imported_samples'],0)
        self.assertEqual(store.read(document['study_id'])['revision'],2)

    def test_validation_auth_missing_calibration_and_paths(self):
        store,document,client=self.setup_client();url='/api/studies/'+document['study_id']+'/speed-observations'
        payload={'expected_revision':1,'trace_ref':'trace.jsonl','calibration_id':'mechanics-only'}
        self.assertEqual(client.post(url,json=payload,headers={'Origin':'https://hostile.example'}).status_code,403)
        for change in ({'extra':1},{'calibration_id':'missing'},{'trace_ref':'../trace.jsonl'},{'expected_revision':True}):
            response=client.post(url,json={**payload,**change});self.assertEqual(response.status_code,422,response.text)
        self.assertEqual(store.read(document['study_id'])['revision'],1)

    def test_edit_during_parse_conflicts_without_overwrite(self):
        store,document,client=self.setup_client();url='/api/studies/'+document['study_id']+'/speed-observations'
        from traffic_api.study_trajectories import extract_speed_samples as original
        def edit(*args,**kwargs):
            result=original(*args,**kwargs);updated=store.read(document['study_id']);updated['name']='Concurrent update'
            store.update(document['study_id'],updated,1);return result
        with patch('traffic_api.study_speed_api.extract_speed_samples',side_effect=edit):
            response=client.post(url,json={'expected_revision':1,'trace_ref':'trace.jsonl','calibration_id':'mechanics-only'})
        self.assertEqual(response.status_code,409,response.text)
        current=store.read(document['study_id']);self.assertEqual(current['name'],'Concurrent update');self.assertEqual(current['speed_samples'],[])


if __name__=='__main__':unittest.main()
