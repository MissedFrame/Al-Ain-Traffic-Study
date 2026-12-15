"""Opt-in real process check. Never touches a camera, relay or survey database."""
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from study_classification.live_uvh_lock import gpu_reservation
from traffic_api.analysis import AnalysisSupervisor
from traffic_api.live_uvh_store import LiveUVHStore
from traffic_api.main import create_app
from test_api import FakeCamera, FakePersistence

ROOT = Path(__file__).resolve().parents[2]
API = '/api/analysis/live-classes'


@unittest.skipUnless(os.environ.get('ALAIN_TEST_LIVE_GPU') == '1', 'requires local demo and CUDA profile')
class LiveProcessTest(unittest.TestCase):
    def test_host_start_busy_gpu_stop_restart_and_classification(self):
        self._run_profile('standard')

    def test_rectangular_host_review_isolated_across_gpu_restart(self):
        self._run_profile('rectangular')

    def _run_profile(self, name):
        from traffic_api.live_profile import resolve_profile
        from traffic_api.live_review_priority import read_evidence
        profile = resolve_profile(name, ROOT/'models/weights/yolov8n.onnx', 6, 'any')
        clip = ROOT / 'output/vision/road-traffic-demo/road-traffic-demo-first-90-seconds.mp4'
        self.assertTrue(clip.is_file())
        workers = []

        def simulate(command, **options):
            command[command.index('--source')] = '--simulate-live'
            workers.append(subprocess.Popen(command, **options))
            return workers[-1]

        camera = FakeCamera()
        persistence = FakePersistence()
        camera_id = str(uuid4())
        persistence.prepare_capture = lambda: camera_id
        with tempfile.TemporaryDirectory(dir=ROOT/'output/vision') as folder, \
                patch('traffic_api.analysis.ROOT', Path(folder)):
            worker = AnalysisSupervisor(
                ROOT / 'vision-openvino/.venv/Scripts/python.exe', ROOT / 'vision/worker.py',
                profile.weights, str(clip), folder, lambda: camera.desired,
                max_fps=30, cpu_threads=profile.threads, cpu_core_type=profile.core_type,
                input_height=profile.input_height, review_evidence=profile.review,
                requested_engine='openvino', process_factory=simulate,
                frame_consumer=persistence.submit_frame, session_consumer=persistence.end_session)
            store = LiveUVHStore(Path(folder) / 'test.sqlite3', None)
            with patch('traffic_api.live_uvh_store.LiveUVHStore', return_value=store):
                app = create_app(supervisor=camera, analysis_supervisor=worker, persistence=persistence)
            with TestClient(app, client=('127.0.0.1', 50000)) as client:
                def wait_for(predicate, timeout=70):
                    deadline = time.monotonic() + timeout
                    while time.monotonic() < deadline:
                        snapshot = client.get(API).json()
                        if predicate(snapshot):
                            return snapshot
                        time.sleep(.1)
                    self.fail(f"No result, state={snapshot['state']}, error={snapshot['error']}, "
                              f"analysis={worker.snapshot().get('last_error')}")

                def action(name):
                    response = client.post('/api/camera/' + name, json={})
                    self.assertEqual(response.status_code, 200, response.text)

                self.assertFalse(client.get(API).json()['enabled'])
                selected = client.put(API, json={'enabled': True, 'camera_id':camera_id, 'continuity': True,
                                                  'divider':[.5,.38,.5,1], 'preview_hz':10})
                self.assertTrue(selected.json()['enabled'], selected.text)
                self.assertEqual(selected.json()['preview_hz'], 10)
                self.assertFalse(workers)
                with gpu_reservation(ROOT):
                    action('start')
                    busy = wait_for(lambda s: s['error'] == 'gpu_busy' and persistence.calls.count('frame') >= 5)
                    self.assertFalse(busy['updates'])
                    self.assertEqual(worker.snapshot()['state'], 'running')
                    action('stop')
                    self.assertIsNotNone(workers[-1].poll())
                    self.assertEqual(client.get(API).json()['last_run']['error'], 'gpu_busy')
                action('start')
                result = wait_for(lambda s: s['metrics'].get('scored', 0) >= 40
                                  and any(x['study_class'] in ('LV','MV','HV','MC') for x in s['updates']))
                sid = result['session_id']
                self.assertNotEqual(sid, busy['session_id'])
                self.assertEqual(result['camera_id'], camera_id)
                self.assertTrue(all(row['track_id'].startswith(sid + ':') for row in result['updates']))
                self.assertEqual(client.get('/api/analysis/latest').json()['frame']['session_id'], sid)
                self.assertEqual(result['metrics']['rejected'], 0)
                action('stop')
                closed = wait_for(lambda s: s['last_run']['storage']['pending'] == 0, 5)
                self.assertFalse(closed['updates'])
                last = closed['last_run']
                self.assertEqual(last['session_id'], sid)
                self.assertEqual(last['state'], 'stopped', str(last))
                self.assertGreater(last['storage']['journaled'], 0)
                self.assertEqual(last['storage']['dropped'], 0)
                from traffic_api.live_uvh_store import read_votes
                context, _ = read_votes(store.path, camera_id, sid, [])
                self.assertTrue(context['complete'], context)
                self.assertTrue(context['metrics']['tracking_sha256'])
                path = Path(folder)/'output/vision/live-review'/sid/'uvh-review.ndjson'
                if profile.review:
                    self.assertEqual(context['tracking']['input_height'], 384)
                    records, _ = read_evidence(path, sid, context['policy_sha256'])
                    self.assertTrue(records)
                    self.assertTrue(all('sampled_detector_disagreements' in r for r in records.values()))
                else:
                    self.assertFalse(path.exists())
                self.assertGreater(context['metrics']['accepted_frames'], 0)
                self.assertFalse(client.put(API, json={'enabled': False}).json()['enabled'])
                self.assertEqual(len(workers), 2)
                self.assertTrue(all(p.poll() == 0 for p in workers))
                with gpu_reservation(ROOT):
                    pass
