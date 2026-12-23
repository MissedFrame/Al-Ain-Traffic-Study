"""Owner-only, isolated comparison controller and timing guards."""
from functools import partial
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch, MagicMock
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from traffic_api import comparison_jobs
from traffic_api.comparison_jobs import Comparisons, coverage_sources, sources
from traffic_api.main import require_local_camera_origin, require_camera_control
from traffic_api.python_runtime import environment_python
from traffic_api.remote_dashboard_server import DashboardIngress

API = '/api/profile-comparison'
ROOT = Path(__file__).resolve().parents[2]


class ProfileComparisonTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        (self.root/'assets').mkdir()
        demo = self.root/'output/vision/road-traffic-demo/road-traffic-demo-first-90-seconds.mp4'
        demo.parent.mkdir(parents=True)
        demo.write_bytes(b'demo')
        self.controller = Comparisons(self.root, lambda: False)
        self.app = app = FastAPI()
        app.state.comparisons = self.controller
        app.include_router(self.controller.router(require_local_camera_origin, require_camera_control))
        self.client = TestClient(app, client=('127.0.0.1', 45100))
        self.addCleanup(self.controller.close)

    def test_nominal_source_whitelist_no_filepaths(self):
        self.assertEqual(self.client.get(API).json(), {'state':'idle'})
        data = self.client.get(API+'/sources').json()
        self.assertEqual(data, [{'id':'90','label':'90 s demo','seconds':90}])
        for value in ('../90', 'C:/xxx', 'both', '180', str(uuid4())):
            self.assertEqual(self.client.post(API, json={'source':value}).status_code, 422)
        self.assertEqual(self.client.post(API, json={'source':'90','run':'path'}).status_code,422)
        self.assertFalse(self.controller.base.exists())

    def test_guest_and_origin_denied(self):
        self.assertEqual(TestClient(self.app).get(API).status_code,403)
        self.assertEqual(self.client.get(API,headers={'origin':'https://invalid.example'}).status_code,403)
        self.assertEqual(self.client.post(API, content='{}',headers={'content-type':'text/plain'}).status_code,415)
        (self.root/'index.html').write_text('<head></head>')
        ingress = DashboardIngress(self.app, self.root, owner_port=8000, guest_port=5180)
        visitor = TestClient(ingress,base_url='http://127.0.0.1:5180',client=('127.0.0.1',45100))
        for path in ('','/sources',f'/{uuid4()}/download'):
            self.assertEqual(visitor.get(API+path).status_code,404)
        self.assertEqual(visitor.post(API, json={'source':'90','coverage_review':True}).status_code,404)

    @patch('traffic_api.comparison_jobs.ProcessJob')
    @patch('traffic_api.comparison_jobs.subprocess.Popen')
    def test_coverage_is_opt_in_exclusive_and_only_accepts_verified_sources(self, spawn, owner):
        from hashlib import sha256
        request = dict(source='90', coverage_review=True)
        for bad in ('true', 1, None):
            self.assertEqual(self.client.post(API,json=dict(request,serial_reference=bad)).status_code,422)
        for other in (False,True):
            result = self.client.post(API,json=dict(source='90', serial_reference=True, evidence_review=other))
            self.assertEqual(result.status_code,422)
        for value in ('true',None,1):
            self.assertEqual(self.client.post(API,json=dict(request,coverage_review=value)).status_code,422)
        self.assertEqual(self.client.post(API,json=request).status_code,422)
        run_id = str(uuid4())
        media = self.root/'data/studio/runs'/run_id/'retained-input.mp4'
        media.parent.mkdir(parents=True)
        media.write_bytes(b'demo')
        media.with_name('status.json').write_text('{}')
        run = dict(demo=False, path=media, frames=2251, seconds=90, run=run_id, version=5,
                   digest=sha256(b'demo').hexdigest(), label='test')
        available = dict(sources(self.root), **{run_id:run})
        for change in (dict(version=4), dict(frames=2250), dict(digest='b'*64)):
            bad = {**available,run_id:dict(run,**change)}
            self.assertNotIn('90',coverage_sources(bad))
        self.assertEqual(coverage_sources(available)['90']['run'],run_id)
        with patch('traffic_api.comparison_jobs.sources',return_value=available):
            self.assertTrue(all(v['coverage_eligible'] for v in self.client.get(API+'/sources').json()))
            for option in ('evidence_review','include_previous'):
                self.assertEqual(self.client.post(API,json={**request,option:True}).status_code,422)
            spawn.assert_not_called()
            spawn.return_value.poll.return_value = None
            response = self.client.post(API,json=request)
            self.assertEqual(response.status_code,202)
            cmd = spawn.call_args.args[0]
            self.assertEqual(Path(cmd[-3]).name,'compare-recording-coverage.py')
            self.assertEqual(cmd[-2:],[response.json()['id'],'90'])
            self.assertEqual(self.client.post(API,json=request).status_code,409)
            self.assertFalse(self.controller.begin_studio_start())
            spawn.return_value.wait.return_value = 1
            self.assertEqual(self.client.post(API+'/'+response.json()['id']+'/stop',json={}).json()['state'],'cancelled')
            owner.return_value.close.assert_called_once()
            serial = self.client.post(API,json=dict(request,serial_reference=True))
            self.assertEqual(serial.status_code,202)
            self.assertEqual(spawn.call_args.args[0][-3:],[serial.json()['id'],'90','--serial-reference'])
            self.controller.close()

    def test_only_completed_drained_matching_recording(self):
        key = str(uuid4())
        run = self.root/'data/studio/runs'/key
        run.mkdir(parents=True)
        (run/'retained-input.mp4').write_bytes(b'sample')
        status = dict(run_id=key,state='completed',drain_state='drained',processed_frames=500,
                      recording_pilot_policy='uvh26_query_aware',input_sha256='a'*64)
        receipt = self.root/'data/studio/data/recording-reports'/key/'automatic-classification-v4.json'
        receipt.parent.mkdir(parents=True)
        receipt.write_text(json.dumps(dict(payload=dict(run_id=key,input_sha256='a'*64,
                                                        scope=dict(end_us=20_000_001)))))
        def write(**override):
            (run/'status.json').write_text(json.dumps(dict(status,**override)))
        write()
        self.assertEqual(sources(self.root)[key]['seconds'],20)
        for values in [dict(input_sha256='b'*64),dict(processed_frames=40000),dict(state='running'),
                       dict(drain_state='pending'),dict(recording_pilot_policy='other')]:
            write(**values)
            self.assertNotIn(key, sources(self.root))
        write(recording_pilot_policy='uvh26_revised_matching')
        self.assertNotIn(key, sources(self.root))
        receipt.rename(receipt.with_name('automatic-classification-v5.json'))
        self.assertEqual(sources(self.root)[key]['version'], 5)
        write(state='preparing')
        self.assertEqual(self.client.post(API,json={'source':'90'}).status_code,409)
        (run/'status.json').write_bytes(b'broken')
        self.assertEqual(list(sources(self.root)),['90'])

    def test_active_capture_or_pending_studio_start_blocks(self):
        self.controller.busy = lambda: True
        self.assertEqual(self.client.post(API,json={'source':'90'}).status_code,409)
        self.controller.busy = lambda: False
        self.assertTrue(self.controller.begin_studio_start())
        self.assertEqual(self.client.post(API,json={'source':'90'}).status_code,409)
        self.controller.end_studio_start()
        self.assertFalse(self.controller.active())

    @patch('traffic_api.comparison_jobs.ProcessJob')
    @patch('traffic_api.comparison_jobs.subprocess.Popen')
    def test_job_interpreter_follows_the_host_layout(self, spawn, owner):
        spawn.return_value.poll.return_value = None
        spawn.return_value.wait.return_value = 1
        for windows, layout in ((True, 'Scripts/python.exe'), (False, 'bin/python')):
            with (self.subTest(windows=windows),
                  patch.object(comparison_jobs, 'environment_python', partial(environment_python, windows=windows))):
                response = self.client.post(API, json={'source':'90'})
                self.assertEqual(response.status_code, 202)
                self.assertEqual(spawn.call_args.args[0][0], str(self.root/'backend/.venv'/layout))
                stopped = self.client.post(API+'/'+response.json()['id']+'/stop', json={})
                self.assertEqual(stopped.json()['state'], 'cancelled')

    @patch('traffic_api.comparison_jobs.ProcessJob')
    @patch('traffic_api.comparison_jobs.subprocess.Popen')
    def test_optional_previous_leg_requires_explicit_boolean(self, spawn, owner):
        for bad in ('true', 1, None):
            response = self.client.post(API, json={'source':'90', 'include_previous':bad})
            self.assertEqual(response.status_code, 422)
        spawn.assert_not_called()
        proc = spawn.return_value
        proc.poll.return_value = None
        response = self.client.post(API, json={'source':'90', 'include_previous':True})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(spawn.call_args.args[0][-3:], [response.json()['id'],'90','--include-previous'])
        self.controller.close()
        owner.return_value.close.assert_called_once()

    @patch('traffic_api.comparison_jobs.ProcessJob')
    @patch('traffic_api.comparison_jobs.subprocess.Popen')
    def test_opt_in_evidence_review_is_strict_and_composes_with_previous(self, spawn, owner):
        for bad in ('false', 'evidence', 1, None):
            response = self.client.post(API,json={'source':'90','evidence_review':bad})
            self.assertEqual(response.status_code,422)
        spawn.assert_not_called()
        spawn.return_value.poll.return_value = None
        response = self.client.post(API,json={'source':'90','evidence_review':True,
                                              'include_previous':True})
        self.assertEqual(response.status_code,202)
        self.assertEqual(spawn.call_args.args[0][-4:],
                         [response.json()['id'],'90','--include-previous','--evidence-review'])
        self.controller.close()
        owner.return_value.close.assert_called_once()

    @patch('traffic_api.comparison_jobs.ProcessJob')
    @patch('traffic_api.comparison_jobs.subprocess.Popen')
    def test_start_refresh_conflict_stop_and_stale_id(self, spawn, owner):
        proc = spawn.return_value
        proc.poll.return_value = None
        proc.wait.return_value = 1
        response = self.client.post(API,json={'source':'90'})
        self.assertEqual(response.status_code,202)
        key = response.json()['id']
        self.assertEqual(spawn.call_args.args[0][-2:],[key,'90'])
        self.assertFalse(self.controller.begin_studio_start())
        self.assertEqual(self.client.post(API,json={'source':'90'}).status_code,409)
        self.assertEqual(self.client.post(API+f'/{uuid4()}/stop',json={}).status_code,409)
        self.assertEqual(self.client.get(API+f'/{key}/download').status_code,404)
        (self.controller.directory/'progress.json').write_text('{"progress": 13}')
        self.assertEqual(self.client.get(API).json(),{'state':'running','id':key,'progress':13})
        self.assertEqual(self.client.post(API+f'/{key}/stop',json={}).json()['state'],'cancelled')
        proc.kill.assert_called_once()
        owner.return_value.close.assert_called_once()
        self.assertFalse(self.controller.active())

    def test_gateway_cannot_overlap_replay(self):
        (self.root/'index.html').write_text('<head></head>')
        gateway = MagicMock()
        gateway.handles.return_value = True
        ingress = DashboardIngress(self.app,self.root,owner_port=8000,guest_port=5180,studio_gateway=gateway)
        client = TestClient(ingress, base_url='http://127.0.0.1:8000', client=('127.0.0.1', 40200))
        with patch.object(self.controller,'active',return_value=True):
            for path in ('/api/prototype/runs','/api/prototype/live-runs'):
                self.assertEqual(client.post(path, json={}).status_code,409)
        gateway.assert_not_called()

    def test_download_after_restart_never_advertises_incomplete_jobs(self):
        key = str(uuid4())
        folder = self.controller.base/key
        folder.mkdir(parents=True)
        (folder/'progress.json').write_text('{"progress": 99}')
        self.assertEqual(self.client.get(API).json(),{'state':'idle'})
        (folder/'evidence.zip').write_bytes(b'files')
        url = API+f'/{key}/download'
        self.assertEqual(self.client.get(url).status_code,404)
        (folder/'result.json').write_text('{"complete":true}')
        self.assertEqual(self.client.get(API).json()['state'],'complete')
        self.assertEqual(self.client.get(url).content,b'files')

    def test_paired_deltas_use_new_voting_and_retain_unmatched(self):
        compare = runpy.run_path(str(ROOT/'scripts/compare-vehicle-profiles.py'))
        unknown = dict(last_estimate='UNKNOWN')
        known = dict(last_estimate='LV')
        change = compare['changes']([(unknown,dict(unknown,alternative='MV')),
            (known,dict(known,alternative='UNKNOWN')), (known,dict(known,alternative='HV')),
            (known,known),(None,known),(unknown,None)])
        self.assertEqual(change, dict(gained=1,lost=1,known_switch=1,same=1,
                                      only_candidate=1,only_production=1))

    def test_revised_vs_full_compares_both_review_estimates(self):
        mod = runpy.run_path(str(ROOT/'scripts/compare-vehicle-profiles.py'))
        a = dict(last_estimate='UNKNOWN', alternative='LV')
        b = dict(last_estimate='UNKNOWN', alternative='HV')
        c = dict(last_estimate='HV', alternative='UNKNOWN')
        self.assertEqual(mod['changes']([(a,b),(a,c),(c,a),(c,c)]),
                         dict(known_switch=1, lost=1, gained=1, same=1))

    def test_previous_summary_requires_historical_policy_on_same_source_and_tracker(self):
        from vision.live_uvh import LEGACY_POLICY_ID, POLICY_ID, policy_sha256
        mod = runpy.run_path(str(ROOT/'scripts/compare-vehicle-profiles.py'))
        event = dict(last_estimate='UNKNOWN', x=.4, source_seconds=1., direction='positive')
        tracker = dict(bus_truck_continuity={'policy_id':'bus_truck_v2'})
        runtime = dict(live_tracking_profile={'tracker':tracker},runtime_properties={'threads':6})
        summary = dict(live_profile='previous', detector_sha256='test', runtime=runtime, source_frames=90,
                       elapsed=3.5, tracks=1, stage_p95_ms={}, policy_id=LEGACY_POLICY_ID,
                       metrics={'hz':10}, policy_sha256=policy_sha256(10, LEGACY_POLICY_ID),
                       source_sha256='abc', line=[], clip_seconds=90, preview_hz=10)
        left = dict(summary, policy_id=POLICY_ID, policy_sha256=policy_sha256(10, POLICY_ID),
                    live_profile='standard')
        legs = dict(previous=dict(session='p', started_utc='now', wall_seconds=10))
        with patch.dict(mod['PAIR'], stats=MagicMock(return_value=dict(classes={'UNKNOWN':1})),
                        load_run=MagicMock(return_value=(summary,[event]))):
            mod['validate_profile'](left)
            for override in [dict(motorcycle_roi={}),
                             dict(bus_truck_continuity={'policy_id':'experimental_heavy_v3'})]:
                bad_runtime = dict(runtime, live_tracking_profile={'tracker':dict(tracker, **override)})
                with self.assertRaisesRegex(ValueError, 'experimental settings'):
                    mod['validate_profile'](dict(left, runtime=bad_runtime))
            result = mod['previous_report'](legs,self.root,left,[dict(event,last_estimate='MV')],
                                            [dict(event,alternative='HV')])
            self.assertEqual(result['classes'],{'UNKNOWN':1})
            self.assertEqual(result['vs_full_changes'],{'gained':1})
            self.assertEqual(result['paired_changes'],{'gained':1})
            self.assertTrue((self.root/'previous/paired_events.csv').is_file())
            other = dict(left,runtime=dict(runtime,live_tracking_profile={'tracker':'different'}))
            for wrong in [other, dict(left, source_sha256='other')]:
                with self.assertRaisesRegex(ValueError,'production detector, tracker and source'):
                    mod['previous_report'](legs,self.root,wrong,[event],[event])
            summary.update(policy_sha256=left['policy_sha256'])
            with self.assertRaisesRegex(ValueError, 'matching policy'):
                mod['previous_report'](legs,self.root,left,[event],[event])
