"""Exercise opt-in host API, worker protocol, revisions and source fences."""
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from traffic_api.analysis import AnalysisSupervisor
from traffic_api.live_uvh_preview import LivePreview
from traffic_api.live_uvh_store import LiveUVHStore, read_votes
from traffic_api.main import create_app
from study_classification.recording_uvh26 import UVH26_MODEL
from vision.live_uvh import ARCHIVED_POLICY_ID, LEGACY_POLICY_ID, POLICY_ID, policy_sha256

from test_api import FakeCamera, FakePersistence
from test_analysis import FakeProcessFactory, FakeJob


def packet(sid, rev=1, **fields):
    row = dict(track_id=sid+':7', revision=rev, frame_id=19, epoch='a', elapsed_us=720000,
               study_class='LV',reason='consistent_track_votes',supporting_views=3)
    return dict(type='live_uvh', session_id=sid, state='running', updates=[row | fields],
                model_sha256=UVH26_MODEL['checkpoint_sha256'],policy_id=POLICY_ID,
                policy_sha256=policy_sha256(10), metrics={'scored':5})


def frame(sid, epoch='a'):
    stamp = datetime.now(timezone.utc).isoformat()
    return dict(type='frame',session_id=sid,frame_id=19,width=640,height=360,
                timestamp=stamp,inference_ms=25,inference_fps=20,image_jpeg_base64='/9j/2Q==',
                source_time=dict(epoch=epoch,pts=18,time_base='1/25',relative_seconds=.72),
                objects=[dict(label='car',track_id=sid+':7',confirmed=True,observed=True,
                              confidence=.94,box=[.25,.3,.5,.7],track_hits=5,
                              first_frame_id=2,first_seen_at=stamp)])


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.p = LivePreview()
        self.sid = str(uuid4())
        self.p.enabled = True
        self.p.begin(self.sid)

    def test_explicit_replay_policy_and_mixed_worker_rejection(self):
        p, sid = self.p, self.sid
        self.assertEqual(p.snapshot(True)['policy_id'], 'uvh26_live_query_aware_v3')
        for previous, current in [(LEGACY_POLICY_ID, POLICY_ID), (POLICY_ID, LEGACY_POLICY_ID),
                                  (LEGACY_POLICY_ID, ARCHIVED_POLICY_ID)]:
            p.begin(sid, policy_id=current)
            p.frame(frame(sid))
            for identity, digest in [(previous, previous), (previous, current), (current, previous)]:
                p.packet(dict(packet(sid), policy_id=identity, policy_sha256=policy_sha256(10, digest)))
            self.assertEqual(p.rejected, 3)
            self.assertFalse(p.snapshot(True)['updates'])
            p.packet(dict(packet(sid), policy_id=current, policy_sha256=policy_sha256(10, current)))
            self.assertEqual(p.snapshot(True)['updates'][0]['study_class'], 'LV')
        p.begin(sid, archived_v1=True)
        self.assertEqual(p.policy_id, ARCHIVED_POLICY_ID)
        with self.assertRaises(ValueError):
            p.begin(sid, archived_v1=True, policy_id=POLICY_ID)
        for invalid in ('uvh26_delay_test_v1', 'uvh26_live_query_aware_v4', ''):
            with self.assertRaises(ValueError):
                p.begin(sid, policy_id=invalid)

    def test_sealed_archive_keeps_each_generation_and_its_original_digest(self):
        with tempfile.TemporaryDirectory() as folder:
            camera = str(uuid4())
            path = Path(folder) / 'journal.sqlite3'
            store = LiveUVHStore(path, None)
            store.bind_camera(camera)
            sessions = {}
            store.open()
            try:
                for identity in (ARCHIVED_POLICY_ID, LEGACY_POLICY_ID, POLICY_ID):
                    sid = str(uuid4())
                    p = LivePreview()
                    p.camera_id, p.store = camera, store
                    p.begin(sid, policy_id=identity)
                    p.frame(frame(sid))
                    sessions[sid] = identity, policy_sha256(10, identity)
                    p.packet(dict(packet(sid), state='stopped', policy_id=identity,
                                  policy_sha256=sessions[sid][1]))
                    p.finish()
            finally:
                store.close()
            for sid, provenance in sessions.items():
                context, votes = read_votes(path, camera, sid, [(None, 7)])
                self.assertEqual((context['policy_id'], context['policy_sha256']), provenance)
                self.assertEqual(context['integrity'], 'verified')
                self.assertTrue(context['complete'], context)
                self.assertEqual(votes[7]['study_class'], 'LV')

    def test_worker_profile_hash_binds_settings(self):
        import json
        import hashlib
        profile = dict(tracker={}, policy_id='live_motion_v1', input_size=640)
        encoded = json.dumps(profile, sort_keys=True, separators=(',', ':')).encode()
        profile['policy_sha256'] = hashlib.sha256(encoded).hexdigest()
        self.assertTrue(self.p.bind_profile(profile))
        self.assertFalse(self.p.bind_profile(dict(profile, input_size=1280)))
        self.p.continuity = True
        self.assertFalse(self.p.bind_profile(profile))
        self.p.finish()
        self.assertEqual(self.p.last['error'], 'frame_writer_rejected')

    def test_delta_totals_stale_and_resync(self):
        p, s = self.p, self.sid
        p.frame(frame(s))
        p.packet(packet(s))
        base = p.snapshot(True)
        cursor = dict(after_session=s, after_revision=base['revision'])
        self.assertTrue(p.snapshot(True, **cursor)['delta'])
        self.assertEqual(p.snapshot(True, **cursor)['updates'], [])
        p.packet(packet(s, 2, study_class='HV'))
        self.assertEqual(p.snapshot(True, **cursor)['updates'][0]['study_class'], 'HV')
        self.assertFalse(p.snapshot(True, totals_only=True)['updates'])
        self.assertFalse(p.snapshot(True, **(cursor | {'after_session':'other'}))['delta'])
        self.assertFalse(p.snapshot(False, **cursor)['updates'])
        self.assertFalse(p.snapshot(True, **cursor)['delta'])

    def test_live_options_bound_to_camera_and_preview_omission_protocol(self):
        with tempfile.TemporaryDirectory() as folder:
            worker = AnalysisSupervisor(__file__,__file__,__file__,'unused',folder,lambda:True,
                requested_engine='openvino',process_factory=FakeProcessFactory(),job_factory=FakeJob)
            s, camera = self.sid, str(uuid4())
            sample = frame(s)
            del sample['image_jpeg_base64']
            sample['preview_omitted'] = True
            self.assertIsNone(worker._validate_frame(sample, s))
            for divider in [[0,0,.01,0], [0,0,1.1,1], [0,0,1,True], [0,0,1,float('nan')]]:
                with self.assertRaises(ValueError):
                    worker.configure_live_classes(False, None, divider=divider, camera_id=camera)
            worker.configure_live_classes(False, None, divider=[.5,.38,.5,1], camera_id=camera,
                                          continuity=True, preview_hz=10)
            with self.assertRaisesRegex(ValueError, 'divider'):
                worker.bind_live_camera(str(uuid4()))
            worker.bind_live_camera(camera)
            args = worker._worker_args(s)
            for flag in ['--live-preview-hz','--live-continuity','--live-divider']:
                self.assertIn(flag, args)
            self.assertTrue(worker._validate_frame(sample, s)['preview_omitted'])
            self.assertIsNone(worker._validate_frame(dict(frame(s),preview_omitted=True), s))

    def test_early_and_out_of_order_revisions_cannot_rewind(self):
        p,s = self.p,self.sid
        p.packet(packet(s,2))
        self.assertFalse(p.snapshot(True)['updates'])
        p.frame(frame(s))
        p.packet(packet(s,1,study_class='MV'))
        self.assertEqual(p.snapshot(True)['updates'][0]['study_class'],'LV')
        self.assertFalse(p.snapshot(False)['updates'])
        p.packet(packet(s,3,study_class='MV'))
        self.assertEqual(p.snapshot(True)['updates'][0]['study_class'],'MV')
        p.packet(dict(packet(s),state='unavailable',updates=[],error='gpu_busy'))
        self.assertFalse(p.snapshot(True)['updates'])

    def test_frame_watermark_excludes_shutdown_drain_and_tracks_large_gaps(self):
        p,s = self.p, self.sid
        p.frame(frame(s))
        second = frame(s)
        second['source_time']['relative_seconds'] += .56
        second['frame_id'] = 33
        p.frame(second)
        p.frame(dict(second, frame_id=34), admitted=False)
        p.finish()
        stats = p.last['metrics']
        self.assertEqual(stats['last_frame_id'], 33)
        self.assertEqual(stats['accepted_frames'], 2)
        self.assertEqual(stats['max_gap_ms'], 560)
        self.assertEqual(stats['gaps_over_500ms'], 1)

    def test_epoch_and_session_changes_invalidate_estimates(self):
        p,s = self.p,self.sid
        p.frame(frame(s))
        p.packet(packet(s))
        p.frame(frame(s,'b'))
        p.packet(packet(s,2))
        self.assertFalse(p.snapshot(True)['updates'])
        p.finish()
        p.begin(str(uuid4()))
        p.packet(packet(s,3))
        self.assertFalse(p.snapshot(True)['updates'])

    def test_stop_accounts_for_unmatched_updates_and_does_not_reuse_them(self):
        p, s = self.p, self.sid
        p.packet(packet(s))
        p.finish()
        self.assertEqual(p.snapshot(False)['last_run']['metrics']['rejected'], 1)
        p.begin(str(uuid4()))
        self.assertFalse(p.waiting)
        self.assertEqual(p.rejected, 0)

    def test_wrong_category_unobserved_or_invalid_clock_cannot_be_classified(self):
        p, s = self.p, self.sid
        f = frame(s)
        f['source_time']['relative_seconds'] = 1e304
        p.frame(f)
        self.assertFalse(p.frames)
        for change in [dict(label='person'), dict(confirmed=False), dict(observed=False)]:
            f = frame(s)
            f['objects'][0].update(change)
            p.frame(f)
            p.packet(packet(s))
            self.assertFalse(p.snapshot(True)['updates'])
        self.assertEqual(p.rejected, 3)

    def test_malformed_and_unsupported_estimates(self):
        p,s = self.p,self.sid
        p.frame(frame(s))
        for bad in [packet(s,track_id=s+':8'),packet(s,elapsed_us=0),packet(s,study_class='bogus'),
                    packet(s,supporting_views=1),packet(s,study_class=[]),packet(s,revision=False),
                    dict(packet(s),model_sha256='0'*64),dict(packet(s),metrics={'n':float('nan')}),
                    dict(packet(s),updates=[{}]*51),dict(packet(s),policy_id='uvh26_delay_test_v1')]:
            p.packet(bad)
        self.assertEqual(p.rejected,10)
        self.assertFalse(p.snapshot(True)['updates'])

    def test_local_opt_in_live_update_stop_and_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            factory = FakeProcessFactory()
            worker = AnalysisSupervisor(__file__,__file__,__file__,'unused',folder,lambda:True,
                requested_engine='openvino',process_factory=factory,job_factory=FakeJob,
                poll_interval_seconds=.01)
            camera, persistence = FakeCamera(), FakePersistence()
            persistence.prepare_capture = lambda: str(uuid4())
            store = LiveUVHStore(Path(folder)/'test.sqlite3',None)
            with patch('traffic_api.live_uvh_store.LiveUVHStore',return_value=store):
                app = create_app(supervisor=camera,analysis_supervisor=worker,persistence=persistence)
            url='/api/analysis/live-classes'
            with TestClient(app,client=('127.0.0.1',50000)) as c:
                self.assertFalse(c.get(url).json()['enabled'])
                archive = f'{url}/export/{uuid4()}/{uuid4()}'
                self.assertEqual(c.get(archive, headers={'Origin':'https://invalid.example'}).status_code,403)
                with patch('traffic_api.live_uvh_export.freeze',side_effect=ValueError('incomplete')):
                    self.assertEqual(c.get(archive).status_code,409)
                def package(snapshot, path):
                    path.mkdir()
                    (path / 'snapshot.json').write_text('{}')
                with patch('traffic_api.live_uvh_export.freeze',return_value={}), \
                     patch('traffic_api.live_uvh_export.export',side_effect=package):
                    response = c.get(archive)
                    self.assertEqual(response.status_code,200)
                    self.assertTrue(response.content.startswith(b'PK'))
                options = dict(enabled=True, divider=[.5,.38,.5,1], continuity=True, preview_hz=10)
                self.assertEqual(c.put(url,json=options).status_code,409)
                options['camera_id'] = str(uuid4())
                self.assertEqual(c.put(url,json=options).json()['divider_camera_id'],options['camera_id'])
                self.assertEqual(c.get(url,params={'totals_only':True}).json()['updates'],[])
                self.assertEqual(c.put(url,json={'enabled':'yes'}).status_code,422)
                self.assertEqual(c.put(url,json={'enabled':True},headers={'Origin':'https://invalid.example'}).status_code,403)
                self.assertTrue(c.put(url,json={'enabled':True}).json()['enabled'])
                self.assertFalse(factory.processes)
                self.assertEqual(c.post('/api/camera/start',json={}).status_code,200)
                self.assertEqual(c.put(url,json={'enabled':False}).status_code,409)
                for _ in range(100):
                    if factory.processes: break
                    time.sleep(.01)
                proc=factory.processes[0]
                sid=worker.snapshot()['session_id']
                self.assertIn('--live-uvh-hz',factory.calls[0][0])
                proc.emit(dict(type='ready',session_id=sid,runtime_backend='openvino',
                               requested_device='cpu',execution_provider='OpenVINOCPU',device='cpu'))
                proc.emit(frame(sid))
                proc.emit(packet(sid))
                for _ in range(100):
                    snapshot=c.get(url).json()
                    if snapshot['updates']: break
                    time.sleep(.01)
                self.assertEqual(snapshot['updates'],packet(sid)['updates'])
                self.assertEqual(c.get('/api/analysis/latest').json()['frame']['objects'][0]['label'],'car')
                self.assertEqual(c.post('/api/camera/stop',json={}).status_code,200)
                closed=c.get(url).json()
                self.assertFalse(closed['updates'])
                self.assertEqual(closed['last_run']['session_id'],sid)
                self.assertFalse(c.put(url,json={'enabled':False}).json()['enabled'])
                self.assertEqual(c.post('/api/camera/start',json={}).status_code,200)
                self.assertNotIn('--live-uvh-hz',worker._worker_args('another'))
                self.assertEqual(c.get(url).json()['session_id'],worker.snapshot()['session_id'])
                c.post('/api/camera/stop',json={})
