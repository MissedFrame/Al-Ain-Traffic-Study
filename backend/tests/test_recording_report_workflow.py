"""Recording report API with isolated storage and the real owner/guest gateway."""

from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from dataset_tools.capture_classes import NO_CAPTURE_CLASS, load_capture_taxonomy
from study_tools.contracts import digest
from traffic_api.live_frame_protocol import AnalysisBusy, AnalysisSlot
from traffic_api.prototype_app import create_prototype_app
from traffic_api.prototype_run_controller import PrototypeRunError
from traffic_api.recording_classification import PILOT_RECEIPT, _PILOT_MODEL
from traffic_api.remote_dashboard_server import DashboardIngress
from traffic_api.reporting_schemes import reporting_schemes
from traffic_api.studio_gateway import StudioGateway
from traffic_api.study_store import StudyConflict


RUN_ID = 'a1000000-0000-4000-8000-000000000001'
OTHER_RUN_ID = 'a1000000-0000-4000-8000-000000000002'
JOB_ID = 'b1000000-0000-4000-8000-000000000001'
OTHER_JOB_ID = 'b1000000-0000-4000-8000-000000000002'
INPUT_ID = 'import-' + '3' * 32
REPORT_PATH = f'/api/prototype/runs/{RUN_ID}/recording-report'
REPORT_BODY = b'%PDF-1.7\nfixture-only bytes; generation tested separately\n'
FULL_END_US = 1_561_323_568


class RecordingReportWorkflowTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.dist = self.root / 'frontend'
        (self.dist / 'assets').mkdir(parents=True)
        (self.dist / 'index.html').write_text('<html><head></head></html>', encoding='utf-8')
        self.run = {'run_id': RUN_ID, 'input_id': INPUT_ID, 'input_sha256': 'a' * 64,
                    'final_status_sha256': 'b' * 64}
        self.imported = SimpleNamespace(input_sha256=self.run['input_sha256'], label='test-traffic.mp4')
        self.reviewed_tracks = 0
        self.facts = self.enterContext(patch('traffic_api.recording_report_api.recording_facts',
                                             side_effect=self.recording_facts))
        self.started = Event()
        self.release = Event()
        self.slot = AnalysisSlot()
        self.writer = self.enterContext(patch('traffic_api.recording_report_api.write_recording_package',
                                              side_effect=self.write_report))
        controller = SimpleNamespace(
            private_root=self.root, recording_imports={INPUT_ID: self.imported},
            _analysis_slot=self.slot,
            resolve_recording_report=self.resolve_recording_report,
            review_scope=Mock(side_effect=AssertionError('Report should not call the review route')),
            resolve_run=Mock(side_effect=AssertionError('Report should use its own run binding')),
            start=Mock(side_effect=AssertionError('Report should not restart inference')),
            import_view=Mock(), close=Mock(return_value={'completed': True}),
        )
        self.controller = controller
        self.app = create_prototype_app(controller=controller, session_factory=Mock(),
                                       project_root=self.root, frontend_dist=self.dist)
        self.owner, self.guest, self.private_calls, self.private_origin = self.dashboard_clients(self.app)
        self.addCleanup(self.release.set)

    def resolve_recording_report(self, run_id):
        if run_id != RUN_ID:
            raise PrototypeRunError(404, 'recording_report_run_not_found')
        return dict(self.run)

    def recording_facts(self, _session_factory, run, *, start_us, end_us, include_reference=False, observe=None):
        self.assertEqual(run, self.run)
        start = 0 if start_us is None else start_us
        end = FULL_END_US if end_us is None else end_us
        if not 0 <= start < end <= FULL_END_US:
            raise ValueError('Outside fixture source span')
        scope = {'start_us': start, 'end_us': end, 'observed_end_us': FULL_END_US - 1,
                 'whole': start == 0 and end == FULL_END_US, 'partial': False}
        count = 1837 if scope['whole'] else 11
        facts = {'scope': scope, 'summary': {'selected_tracks': count, 'reviewed_tracks': self.reviewed_tracks,
                                            'last_frame_id': 46482}}
        if observe is not None:
            facts.update(facts_mode='observed_v1', observed_facts_sha256='d' * 64,
                         tracks=[],
                         intervals=[{'start_us': start, 'end_us': end, 'track_starts': count,
                                     'motor_vehicle_track_starts': count}])
            facts['summary']['observed_frames'] = 46482
            facts['summary']['motor_vehicle_tracks'] = count
        result = {**facts, 'facts_sha256': digest(facts)}
        if include_reference:
            result['reference_tracks'] = {12: {'first_frame_id': 1}}
        return result

    def write_report(self, destination, facts, *, source_label, run, measurement):
        self.assertEqual(source_label, 'test-traffic.mp4')
        self.assertIsNone(measurement)
        self.assertEqual(run, self.run)
        files = [{'name': 'report.pdf', 'bytes': len(REPORT_BODY), 'sha256': sha256(REPORT_BODY).hexdigest()}]
        manifest = {'files': files, 'facts': facts}
        if 'results_sha256' in facts:
            manifest.update(schema_version=1, report_type='recording_analysis', field_accepted=False,
                            summary=facts['summary'], scope=facts['scope'],
                            provenance={'run_id': run['run_id'], 'final_status_sha256': run['final_status_sha256'],
                                        **{key: facts[key] for key in ('facts_mode', 'facts_sha256',
                                            'observed_facts_sha256', 'results_sha256', 'automatic_classification',
                                            'automatic_classification_receipt_sha256')}})
        (destination / 'report.pdf').write_bytes(REPORT_BODY)
        (destination / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
        self.started.set()
        if not self.release.wait(5):
            raise RuntimeError('Test did not release the report writer')
        return manifest

    def dashboard_clients(self, private_app):
        private = self.enterContext(TestClient(private_app, base_url='http://127.0.0.1:18086',
                                               client=('127.0.0.1', 40000)))
        private_calls = []

        class Transport(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def forward(self):
                private_calls.append((self.command, self.path, self.headers.get('Origin')))
                body = self.rfile.read(int(self.headers.get('Content-Length', '0')))
                headers = dict(self.headers)
                # Translate the isolated ephemeral listener to the private app's
                # fixed production host. The outer gateway still sees real HTTP.
                headers['Host'] = '127.0.0.1:18086'
                headers['Origin'] = 'http://127.0.0.1:18086'
                response = private.request(self.command, self.path, content=body, headers=headers)
                self.send_response(response.status_code)
                for key, value in response.headers.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(response.content)

            do_GET = forward
            do_POST = forward

        server = ThreadingHTTPServer(('127.0.0.1', 0), Transport)
        worker = Thread(target=server.serve_forever, kwargs={'poll_interval': .03}, daemon=True)
        worker.start()

        def close_server():
            server.shutdown()
            server.server_close()
            worker.join(timeout=5)

        self.addCleanup(close_server)
        ingress = DashboardIngress(FastAPI(), self.dist, owner_port=8000, guest_port=5180,
                                   studio_gateway=StudioGateway(private_port=server.server_port))
        owner = TestClient(ingress, base_url='http://127.0.0.1:8000', client=('127.0.0.1', 40000))
        guest = TestClient(ingress, base_url='http://127.0.0.1:5180', client=('127.0.0.1', 40000))
        self.addCleanup(owner.close)
        self.addCleanup(guest.close)
        return owner, guest, private_calls, f'http://127.0.0.1:{server.server_port}'

    @staticmethod
    def request(job_id=JOB_ID, **changes):
        return {'operation_id': job_id, 'start_us': None, 'end_us': None, 'measurements': None,
                'expected_facts_sha256': 'c' * 64, **changes}

    def assert_error(self, response, status, code):
        self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(response.json()['detail']['code'], code)

    def get_job(self, job_id=JOB_ID):
        response = self.owner.get(f'{REPORT_PATH}/jobs/{job_id}')
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()['job']

    def wait_for_terminal(self, job_id=JOB_ID):
        deadline = monotonic() + 5
        while monotonic() < deadline:
            job = self.get_job(job_id)
            if job['state'] in {'completed', 'failed', 'interrupted'}:
                return job
            sleep(.01)
        self.fail('Report job did not reach a terminal state')

    def test_observed_mode_preview_and_job_reconcile_through_owner_gateway(self):
        legacy = self.owner.get(REPORT_PATH).json()
        self.assertNotIn('observed_facts_sha256', legacy)
        self.assertNotIn('automatic_classification', legacy)
        self.assertNotIn('results_sha256', legacy)
        preview_response = self.owner.get(REPORT_PATH + '?facts_mode=observed_v1&start_us=0&end_us=1544000')
        self.assertEqual(preview_response.status_code, 200, preview_response.text)
        preview = preview_response.json()
        self.assertEqual(preview['facts_mode'], 'observed_v1')
        self.assertEqual(preview['scope']['end_us'], 1_544_000)
        self.assertEqual(preview['summary']['observed_frames'], 46_482)
        self.assertEqual(preview['intervals'][0]['motor_vehicle_track_starts'], 11)
        self.assertEqual(preview['automatic_classification'], {'state': 'unavailable'})
        classification = {'state': 'exploratory', 'model_id': 'example/TinyCLIP',
                          'counts': {'LV': 10, 'MV': 0, 'HV': 0, 'MC': 0, 'UNKNOWN': 1},
                          'observed_facts_sha256': preview['observed_facts_sha256']}
        with patch('traffic_api.recording_report_api.classification_snapshot',
                   return_value=(classification, 'e' * 64)) as classify:
            exploratory = self.owner.get(REPORT_PATH + '?facts_mode=observed_v1&start_us=0&end_us=1544000').json()
            self.assertEqual(exploratory['automatic_classification']['state'], 'exploratory')
            self.assertEqual(exploratory['facts_sha256'], preview['facts_sha256'])
            self.assertEqual(exploratory['summary'], preview['summary'])
            self.assertNotEqual(exploratory['results_sha256'], preview['results_sha256'])
            classify.assert_called_once()
        self.assert_error(self.owner.get(REPORT_PATH + '?facts_mode=unknown'), 422,
                          'invalid_recording_report_facts_mode')
        request = self.request(facts_mode='observed_v1', start_us=0, end_us=1_544_000,
                               expected_facts_sha256=preview['facts_sha256'])
        self.assert_error(self.owner.post(REPORT_PATH + '/jobs', json={**request, 'facts_mode': None}),
                          422, 'invalid_recording_report_facts_mode')
        response = self.owner.post(REPORT_PATH + '/jobs', json=request)
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json()['job']['facts_mode'], 'observed_v1')
        self.assertTrue(self.started.wait(5))
        self.release.set()
        terminal = self.wait_for_terminal()
        self.assertEqual(terminal['state'], 'completed')
        self.assertEqual(terminal['observed_facts_sha256'], preview['observed_facts_sha256'])
        self.assertEqual(terminal['summary'], preview['summary'])
        self.assertNotIn('automatic_classification', terminal)
        self.assertNotIn('results_sha256', terminal)
        self.assertEqual(self.owner.post(REPORT_PATH + '/jobs', json=request).json()['job'], terminal)
        legacy_request = {key: value for key, value in request.items() if key != 'facts_mode'}
        self.assert_error(self.owner.post(REPORT_PATH + '/jobs', json=legacy_request), 409,
                          'recording_report_operation_conflict')

    def test_preview_adds_client_class_lists_only_for_a_summary_with_capture_classes(self):
        observed_route = REPORT_PATH + '?facts_mode=observed_v1'
        unavailable = self.owner.get(observed_route).json()
        self.assertNotIn('reporting_schemes', unavailable)
        four_class = {'state': 'exploratory', 'model_id': 'iisc-aim/UVH-26/UVH-26-MV-RT-DETRv2-S.pth',
                      'policy_id': 'uvh26_revised_matching_v1', 'observed_facts_sha256': 'd' * 64,
                      'counts': {'LV': 1800, 'MV': 0, 'HV': 30, 'MC': 0, 'UNKNOWN': 7}}
        capture_classes = [item['code'] for item in load_capture_taxonomy()['classes']]
        zero_shot = {**four_class, 'model_id': 'google/siglip2-base-patch16-256', 'policy_id': 'zero_shot_track_v1',
                     'capture_counts': {**dict.fromkeys(capture_classes, 0), 'CAR': 1700, 'PICKUP': 100,
                                        'ARTICULATED_TRUCK': 30, NO_CAPTURE_CLASS: 7}}

        def preview(classification):
            with patch('traffic_api.recording_report_api.classification_snapshot',
                       return_value=(classification, 'e' * 64)):
                return self.owner.get(observed_route)

        without_capture_classes = preview(four_class).json()
        self.assertNotIn('reporting_schemes', without_capture_classes)
        self.assertEqual(without_capture_classes['automatic_classification'], four_class)
        self.assertEqual(without_capture_classes['results_sha256'], digest({
            'schema_version': 1, 'facts_sha256': unavailable['facts_sha256'],
            'automatic_classification': four_class, 'automatic_classification_receipt_sha256': 'e' * 64}))

        with_capture_classes = preview(zero_shot).json()
        self.assertEqual(with_capture_classes['automatic_classification'], zero_shot)
        self.assertEqual(with_capture_classes['reporting_schemes'], reporting_schemes(zero_shot))
        self.assertEqual(with_capture_classes['reporting_schemes']['total'],
                         with_capture_classes['summary']['motor_vehicle_tracks'])
        self.assertEqual(set(with_capture_classes) - set(without_capture_classes), {'reporting_schemes'})

        fewer = {**zero_shot, 'counts': {**zero_shot['counts'], 'LV': 1799},
                 'capture_counts': {**zero_shot['capture_counts'], 'CAR': 1699}}
        self.assert_error(preview(fewer), 409, 'recording_report_reporting_classes_conflict')
        self.assert_error(preview({**zero_shot, 'capture_counts': {**zero_shot['capture_counts'], 'CAR': 1699}}),
                          409, 'recording_report_reporting_classes_conflict')

    def test_exact_results_reject_changed_pilot_receipt_with_same_totals_and_freeze_completed_job(self):
        self.run.update(session_id='c1000000-0000-4000-8000-000000000001', run_manifest_sha256='c' * 64)
        track = {'track_id': 'd1000000-0000-4000-8000-000000000001',
                 'source_track_id': 1, 'observed_label': 'car'}

        def selected_facts(*args, **kwargs):
            facts = self.recording_facts(*args, **kwargs)
            if kwargs.get('observe') is not None:
                facts['tracks'] = [track]
                facts['summary']['motor_vehicle_tracks'] = 1
                facts['facts_sha256'] = digest({key: value for key, value in facts.items() if key != 'facts_sha256'})
            return facts

        self.facts.side_effect = selected_facts
        observed_route = REPORT_PATH + '?facts_mode=observed_v1'
        unavailable = self.owner.get(observed_route).json()
        self.assertEqual(unavailable['automatic_classification'], {'state': 'unavailable'})
        run_dir = self.root / 'data' / 'recording-reports' / RUN_ID
        run_dir.mkdir(parents=True)
        receipt = run_dir / PILOT_RECEIPT

        def write_pilot(reason):
            payload = {'schema_version': 1, **self.run,
                       'observed_facts_sha256': unavailable['observed_facts_sha256'],
                       'scope': {'start_us': 0, 'end_us': FULL_END_US}, 'model': dict(_PILOT_MODEL),
                       'rows': [{key: track[key] for key in ('track_id', 'source_track_id')} |
                                {'study_class': 'UNKNOWN', 'reason': reason}]}
            payload.pop('input_id')
            canonical = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=True,
                                   allow_nan=False).encode('ascii')
            receipt.write_text(json.dumps({'payload': payload, 'payload_sha256': sha256(canonical).hexdigest()}),
                               encoding='utf-8')

        write_pilot('low_score_or_margin')
        first = self.owner.get(observed_route).json()
        self.assertEqual(first['automatic_classification']['state'], 'exploratory')
        self.assertNotEqual(first['results_sha256'], unavailable['results_sha256'])
        write_pilot('insufficient_views')
        current = self.owner.get(observed_route).json()
        self.assertEqual(first['automatic_classification'], current['automatic_classification'])
        self.assertEqual(first['facts_sha256'], current['facts_sha256'])
        self.assertNotEqual(first['results_sha256'], current['results_sha256'])

        jobs = REPORT_PATH + '/jobs'
        stale = self.request(facts_mode='observed_v1', expected_facts_sha256=first['facts_sha256'],
                             expected_results_sha256=first['results_sha256'])
        invalid = {key: value for key, value in stale.items() if key != 'facts_mode'}
        self.assert_error(self.owner.post(jobs, json=invalid), 422, 'invalid_recording_report_results')
        self.assertEqual(self.owner.post(jobs, json=stale).status_code, 202)
        failed = self.wait_for_terminal()
        self.assertEqual(failed['state'], 'failed')
        self.assertEqual(failed['error'], 'recording_report_results_changed')
        self.assertEqual(failed['files'], [])
        self.assertFalse(self.writer.called)

        updated = {**stale, 'operation_id': OTHER_JOB_ID, 'expected_results_sha256': current['results_sha256']}
        response = self.owner.post(jobs, json=updated)
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json()['job']['expected_results_sha256'], current['results_sha256'])
        self.assertTrue(self.started.wait(5))
        self.release.set()
        package = self.wait_for_terminal(OTHER_JOB_ID)
        self.assertEqual(package['state'], 'completed')
        self.assertEqual(package['results_sha256'], current['results_sha256'])
        self.assertEqual(package['automatic_classification'], current['automatic_classification'])
        self.assertEqual(self.owner.post(jobs, json=updated).json()['job'], package)
        self.assert_error(self.owner.post(jobs, json={**updated, 'expected_results_sha256': first['results_sha256']}),
                          409, 'recording_report_operation_conflict')

        receipt.unlink()
        self.assertEqual(self.owner.get(observed_route).json()['results_sha256'], unavailable['results_sha256'])
        self.assertEqual(self.get_job(OTHER_JOB_ID), package)
        download = f'{jobs}/{OTHER_JOB_ID}/files/report.pdf'
        self.assertEqual(self.owner.get(download).content, REPORT_BODY)
        job_path = run_dir / OTHER_JOB_ID / 'job.json'
        job_bytes = job_path.read_bytes()
        modified = json.loads(job_bytes)
        modified['files'][0]['sha256'] = '0' * 64
        job_path.write_text(json.dumps(modified), encoding='utf-8')
        self.assert_error(self.owner.get(download), 409, 'recording_report_job_integrity_conflict')
        job_path.write_bytes(job_bytes)
        manifest_path = run_dir / OTHER_JOB_ID / 'files' / 'manifest.json'
        manifest_path.write_bytes(manifest_path.read_bytes() + b' ')
        self.assert_error(self.owner.get(download), 409, 'recording_report_job_integrity_conflict')

    def test_report_retries_share_admission_and_publish_downloads_atomically(self):
        jobs_path = f'{REPORT_PATH}/jobs'
        file_path = f'{jobs_path}/{JOB_ID}/files/report.pdf'
        preview = self.owner.get(REPORT_PATH)
        self.assertEqual(preview.status_code, 200, preview.text)
        request = self.request(expected_facts_sha256=preview.json()['facts_sha256'])
        response = self.owner.post(jobs_path, json=request)
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json()['job']['state'], 'queued')
        self.assertTrue(self.started.wait(5), 'report writer did not reach staged publication')
        running = self.get_job()
        self.assertEqual((running['state'], running['stage']), ('running', 'write_package'))
        self.assertEqual(running['run_status_sha256'], self.run['final_status_sha256'])
        self.assertEqual(running['summary']['selected_tracks'], 1837)
        self.assertEqual(running['end_us'], FULL_END_US)
        self.assert_error(self.owner.get(file_path), 404, 'recording_report_artifact_not_found')

        retry = self.owner.post(jobs_path, json=request)
        self.assertEqual(retry.status_code, 202, retry.text)
        self.assertEqual(retry.json()['job']['job_id'], JOB_ID)
        self.assert_error(self.owner.post(jobs_path, json={**request, 'start_us': 0, 'end_us': 1_544_000}), 409,
                          'recording_report_operation_conflict')
        self.assert_error(self.owner.post(jobs_path, json={**request, 'operation_id': OTHER_JOB_ID}), 409,
                          'recording_report_worker_busy')
        with self.assertRaises(StudyConflict):
            with self.app.state.study_router.study_package_jobs.synchronous():
                self.fail('Legacy package export must share report admission')

        self.release.set()
        completed = self.wait_for_terminal()
        self.assertEqual(completed['state'], 'completed', completed)
        self.assertEqual(completed['files'][0]['sha256'], sha256(REPORT_BODY).hexdigest())
        self.assertEqual({item['name'] for item in completed['files']}, {'manifest.json', 'report.pdf'})
        download = self.owner.get(file_path)
        self.assertEqual(download.status_code, 200, download.text)
        self.assertEqual(download.content, REPORT_BODY)
        self.assertEqual(download.headers['content-type'], 'application/pdf')
        self.assertEqual(download.headers['content-disposition'], 'attachment; filename="report.pdf"')
        self.assertEqual(download.headers['cache-control'], 'private, no-store')
        self.assertEqual(download.headers['x-content-type-options'], 'nosniff')
        self.assertIn(('GET', file_path, self.private_origin), self.private_calls)
        self.assertEqual(self.guest.get(file_path).status_code, 404)

        future_retry = self.owner.post(jobs_path, json=request)
        self.assertEqual(future_retry.status_code, 202, future_retry.text)
        self.assertEqual(future_retry.json()['job'], completed)
        self.writer.assert_called_once()
        self.controller.start.assert_not_called()

        wrong_source_path = file_path.replace(RUN_ID, OTHER_RUN_ID)
        self.assert_error(self.owner.get(wrong_source_path), 404, 'recording_report_job_not_found')
        self.assert_error(self.owner.get(file_path.replace('report.pdf', 'other.pdf')), 404,
                          'recording_report_artifact_not_found')
        artifact = self.root / 'data' / 'recording-reports' / RUN_ID / JOB_ID / 'files' / 'report.pdf'
        artifact.write_bytes(REPORT_BODY[:-1] + b'!')
        self.assert_error(self.owner.get(file_path), 409, 'recording_report_artifact_integrity_conflict')

    def test_preview_validates_scope_and_keeps_routes_private(self):
        query = '?start_us=0&end_us=1544000'
        owner_preview = self.owner.get(REPORT_PATH + query)
        self.assertEqual(owner_preview.status_code, 200, owner_preview.text)
        self.assertEqual(owner_preview.json()['summary']['selected_tracks'], 11)
        self.assertEqual(owner_preview.json()['scope']['end_us'], 1_544_000)
        self.assertEqual(owner_preview.json()['jobs'], [])
        self.assertEqual(self.private_calls, [('GET', REPORT_PATH + query, self.private_origin)])

        for query in ('?start_us=4&end_us=4', '?start_us=0&start_us=1&end_us=5', '?unsupported=10',
                      '?start_us=0', '?end_us=1544000'):
            with self.subTest(query=query):
                self.assert_error(self.owner.get(REPORT_PATH + query), 422, 'invalid_recording_report_range')
        self.assert_error(self.owner.get(f'{REPORT_PATH}?start_us=0&end_us={FULL_END_US + 1}'), 422,
                          'invalid_recording_report_range_or_facts')
        for payload in (self.request(start_us=0), self.request(end_us=1_544_000),
                        self.request(start_us=True, end_us=1_544_000)):
            with self.subTest(payload=payload):
                self.assert_error(self.owner.post(f'{REPORT_PATH}/jobs', json=payload), 422,
                                  'invalid_recording_report_range')
        self.assert_error(self.owner.post(f'{REPORT_PATH}/jobs', json=self.request(extra=True)), 422,
                          'invalid_recording_report_request')
        calls = list(self.private_calls)
        for path, method in ((REPORT_PATH, 'GET'), (f'{REPORT_PATH}/jobs', 'POST'),
                             (f'{REPORT_PATH}/jobs/{JOB_ID}', 'GET'),
                             (f'{REPORT_PATH}/jobs/{JOB_ID}/files/report.pdf', 'GET')):
            body = {'json': self.request()} if method == 'POST' else {}
            with self.subTest(path=path, method=method):
                response = self.guest.request(method, path, headers={'Host': '127.0.0.1:8000'}, **body)
                self.assertEqual(response.status_code, 404)
                response = self.owner.request(method, path, headers={'Origin': 'https://elsewhere.invalid'}, **body)
                self.assert_error(response, 403, 'studio_origin_mismatch')
        self.assertEqual(self.private_calls, calls)
        self.writer.assert_not_called()

    def test_job_rejects_a_changed_preview_without_publishing(self):
        preview = self.owner.get(REPORT_PATH)
        self.assertEqual(preview.status_code, 200, preview.text)
        request = self.request(expected_facts_sha256=preview.json()['facts_sha256'])
        self.reviewed_tracks = 1

        response = self.owner.post(f'{REPORT_PATH}/jobs', json=request)
        self.assertEqual(response.status_code, 202, response.text)
        failed = self.wait_for_terminal()
        self.assertEqual((failed['state'], failed['error'], failed['files']),
                         ('failed', 'recording_report_preview_changed', []))
        self.writer.assert_not_called()
        self.assert_error(self.owner.get(f'{REPORT_PATH}/jobs/{JOB_ID}/files/report.pdf'), 404,
                          'recording_report_artifact_not_found')

    def test_geometry_replay_respects_the_shared_slot_and_releases_it_on_failure(self):
        (self.root / 'runs' / RUN_ID).mkdir(parents=True)
        preview = self.owner.get(REPORT_PATH)
        self.assertEqual(preview.status_code, 200, preview.text)
        line = {'name': 'Test line', 'start': [.2, .5], 'end': [.8, .5],
                'positive_label': 'Northbound', 'negative_label': 'Southbound'}
        payload = self.request(expected_facts_sha256=preview.json()['facts_sha256'], measurements={'lines': [line]})
        jobs_path = f'{REPORT_PATH}/jobs'
        self.slot.acquire('live', OTHER_JOB_ID)
        self.assert_error(self.owner.post(jobs_path, json=payload), 409, 'analysis_busy')
        self.assert_error(self.owner.get(f'{jobs_path}/{JOB_ID}'), 404, 'recording_report_job_not_found')
        self.slot.release('live', OTHER_JOB_ID, drained=True, child_exited=True)

        def fail_replay(source, _cache, run, reference_tracks, config, *, start_us, end_us, cancelled):
            self.assertEqual(source, self.root / 'runs' / RUN_ID)
            self.assertEqual(run['durable_last_frame_id'], 46482)
            self.assertEqual(reference_tracks, {12: {'first_frame_id': 1}})
            self.assertEqual(config['lines'], [line])
            self.assertEqual((start_us, end_us), (0, FULL_END_US))
            self.assertFalse(cancelled())
            self.started.set()
            if not self.release.wait(5):
                raise RuntimeError('Test did not release geometry replay')
            raise ValueError('Fixture does not have integrity-protected observations')

        with patch('traffic_api.recording_report_api.measure_recording', side_effect=fail_replay) as replay:
            first = self.owner.post(jobs_path, json=payload)
            self.assertEqual(first.status_code, 202, first.text)
            self.assertTrue(self.started.wait(5), 'geometry replay never started')
            self.assertEqual(self.get_job()['stage'], 'replay_trajectories')
            self.assertEqual(self.slot.snapshot(), (('file', JOB_ID, False),))
            with self.assertRaises(AnalysisBusy):
                self.slot.acquire('live', OTHER_JOB_ID)
            with self.assertLogs('traffic_api.recording_report_api', level='WARNING'):
                self.release.set()
                job = self.wait_for_terminal()
            replay.assert_called_once()

        self.assertEqual((job['state'], job['error'], job['files']),
                         ('failed', 'recording_trajectory_validation_failed', []))
        deadline = monotonic() + 5
        while self.slot.snapshot() and monotonic() < deadline:
            sleep(.01)
        self.assertEqual(self.slot.snapshot(), ())
        self.assertEqual(self.get_job(), job)
        with self.app.state.study_router.study_package_jobs.synchronous():
            pass
        self.writer.assert_not_called()
        self.assert_error(self.owner.get(f'{jobs_path}/{JOB_ID}/files/report.pdf'), 404,
                          'recording_report_artifact_not_found')
