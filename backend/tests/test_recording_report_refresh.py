"""Reusing an immutable measured report freezes current operator facts."""

import csv
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from study_tools.contracts import digest
from study_tools.prototype_reports import prototype_cell_encode
from traffic_api.prototype_run_controller import PrototypeRunError, _atomic
from traffic_api.recording_measurements import _digest as geometry_digest
from traffic_api.recording_measurements import validate_measurement_config
from traffic_api.recording_report import COVERAGE_COLUMNS, EVENT_COLUMNS
from traffic_api.recording_report_api import RecordingReportJobs


RUN = 'a2000000-0000-4000-8000-000000000001'
OTHER = 'a2000000-0000-4000-8000-000000000002'
SOURCE = 'b2000000-0000-4000-8000-000000000001'
REFRESH = 'b2000000-0000-4000-8000-000000000002'
CHAIN = 'b2000000-0000-4000-8000-000000000003'
NATIVE_END = 1_500_001
SOURCE_FACTS = '8' * 64
CURRENT_FACTS = '9' * 64
SUMMARY = {'passages': [], 'turns': [], 'speeds': []}


def _write(path, value):
    path.write_text(json.dumps(value), encoding='utf-8')


class RecordingReportRefreshTests(TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory())
        self.root = Path(temporary)
        (self.root / 'data' / 'studies').mkdir(parents=True)
        (self.root / 'runs' / RUN).mkdir(parents=True)
        self.run = {'run_id': RUN, 'input_id': 'import-fixture', 'input_sha256': '2' * 64,
                    'run_manifest_sha256': '3' * 64, 'final_status_sha256': '4' * 64,
                    'session_id': 'fixture-session'}
        self.config = validate_measurement_config({
            'lines': [{'name': ' North gate ', 'start': [0, .5], 'end': [1, .5],
                       'positive_label': 'South', 'negative_label': 'North'}],
            'turns': {'approaches': [
                {'key': 'north', 'label': 'North', 'start': [.3, .2], 'end': [.7, .2],
                 'enter_direction': 'negative_to_positive'},
                {'key': 'south', 'label': 'South', 'start': [.3, .8], 'end': [.7, .8],
                 'enter_direction': 'positive_to_negative'}],
                'routes': [{'from_approach': 'north', 'to_approach': 'south', 'turn': 'through'}]},
            'speeds': [{'name': 'Section', 'gate_a': {'start': [.3, .2], 'end': [.7, .2]},
                        'gate_b': {'start': [.3, .8], 'end': [.7, .8]},
                        'distance_m': 10, 'reference': 'Bench fixture'}]})
        self.proof = {'geometry_sha256': geometry_digest(self.config), 'raw_log_sha256': '5' * 64,
                      'trajectory_sha256': '6' * 64, 'geometry_policy_version': 1}
        self.controller = SimpleNamespace(
            private_root=self.root, recording_imports={'import-fixture': SimpleNamespace(
                input_sha256=self.run['input_sha256'], label='clip.mp4')},
            resolve_recording_report=lambda run_id: {**self.run, 'run_id': run_id},
            start=Mock(side_effect=AssertionError('Refreshing must never start inference')))
        self.db = Mock()
        self.jobs = RecordingReportJobs(project_root=self.root, controller=self.controller, session_factory=self.db)
        self.addCleanup(self.jobs.close)
        self.reference_tracks = [{'id': 'fixture-track'}]
        self.facts = self.enterContext(patch('traffic_api.recording_report_api.recording_facts',
                                             side_effect=self.recording_facts))
        self.replay = self.enterContext(patch('traffic_api.recording_report_api.measure_recording',
                                              side_effect=self.replay_measurements))
        self.writer = self.enterContext(patch('traffic_api.recording_report_api.write_recording_package',
                                               side_effect=self.write_package))

    @staticmethod
    def scope(start=None, end=None):
        start = 0 if start is None else start
        end = NATIVE_END if end is None else end
        return {'start_us': start, 'end_us': end, 'observed_end_us': NATIVE_END - 1,
                'whole': start == 0 and end == NATIVE_END, 'partial': False}

    def measurement(self, scope, config, *, study_class=None):
        return {'config': config, 'summaries': SUMMARY,
                'events': [{'kind': 'passage', 'source_track_id': 12, 'line_or_route': 'North gate',
                            'elapsed_us': scope['start_us'], 'study_class': study_class}],
                'coverage': [{'start_us': scope['start_us'], 'end_us': scope['end_us'],
                              'observed_us': scope['end_us'] - scope['start_us'], 'status': 'complete'}],
                'source': {
            **self.proof, **{key: self.run[key] for key in ('run_id', 'input_sha256', 'run_manifest_sha256',
                                                            'final_status_sha256')},
            'last_elapsed_us': NATIVE_END - 1, 'selected_start_us': scope['start_us'],
            'selected_end_us': scope['end_us'], 'field_accepted': False}}

    def write_package(self, destination, facts, *, source_label, run, measurement, refresh_source=None):
        self.assertEqual(source_label, 'clip.mp4')
        self.assertEqual(run['session_id'], self.run['session_id'])
        manifest = {
            'schema_version': 1, 'report_type': 'recording_analysis', 'field_accepted': False,
            'scope': facts['scope'], 'summary': facts['summary'], 'measurement_summary': measurement['summaries'],
            'provenance': {**self.run, 'facts_sha256': facts['facts_sha256'],
                           'measurement_source': measurement['source'], 'measurement_config': measurement['config']},
            'files': []}
        if refresh_source is not None:
            manifest['provenance']['refresh_source'] = refresh_source
        for name, key, columns in (('measurement_events.csv', 'events', EVENT_COLUMNS),
                                   ('measurement_coverage.csv', 'coverage', COVERAGE_COLUMNS)):
            path = destination / name
            with path.open('w', encoding='utf-8-sig', newline='') as handle:
                writer = csv.writer(handle)
                writer.writerow(columns)
                for row in measurement[key]:
                    writer.writerow([prototype_cell_encode(row.get(column)) for column in columns])
            data = path.read_bytes()
            manifest['files'].append({'name': name, 'bytes': len(data), 'sha256': sha256(data).hexdigest()})
        _write(destination / 'manifest.json', manifest)
        return manifest

    def publish_source(self, start=None, end=None, *, state='completed', measured=True):
        source = self.jobs._directory(RUN, create=True) / SOURCE
        (source / 'files').mkdir(parents=True)
        scope = self.scope(start, end)
        request = {'measurements': self.config if measured else None, 'start_us': start, 'end_us': end,
                   'expected_facts_sha256': SOURCE_FACTS}
        _write(source / 'request.json', request)
        manifest = self.write_package(source / 'files', {'scope': scope, 'summary': {'reviewed_tracks': 0},
                                                        'facts_sha256': SOURCE_FACTS},
                                      source_label='clip.mp4', run=self.run,
                                      measurement=self.measurement(scope, self.config))
        value = (source / 'files' / 'manifest.json').read_bytes()
        job = {'run_id': RUN, 'job_id': SOURCE, 'state': state, 'measurement': measured,
               'created_at': '2026-01-01T00:00:00+00:00', 'measurement_summary': SUMMARY,
               'run_status_sha256': self.run['final_status_sha256'], 'expected_facts_sha256': SOURCE_FACTS,
               'request_sha256': digest(request), 'start_us': scope['start_us'], 'end_us': scope['end_us'],
               'files': [{'name': 'manifest.json', 'bytes': len(value), 'sha256': sha256(value).hexdigest()},
                         *manifest['files']]}
        _write(source / 'job.json', job)
        return source

    def recording_facts(self, db, run, *, start_us, end_us, include_reference=False):
        self.assertIs(db, self.db)
        self.assertEqual(run, self.run)
        result = {'scope': self.scope(start_us, end_us), 'summary': {'reviewed_tracks': 1, 'last_frame_id': 42},
                  'facts_sha256': CURRENT_FACTS}
        if include_reference:
            result['reference_tracks'] = self.reference_tracks
        return result

    def replay_measurements(self, run_parent, _cache, run, tracks, config, *, start_us, end_us, cancelled):
        self.assertEqual(run_parent, self.root / 'runs' / RUN)
        self.assertEqual(run['durable_last_frame_id'], 42)
        self.assertIs(run['durable_session_closed'], True)
        self.assertIs(tracks, self.reference_tracks)
        self.assertEqual(config, self.config)
        self.assertFalse(cancelled())
        return self.measurement(self.scope(start_us, end_us), config, study_class='LV')

    def body(self, **changes):
        return {'operation_id': REFRESH, 'source_job_id': SOURCE, 'start_us': None, 'end_us': None,
                'expected_facts_sha256': CURRENT_FACTS, 'measurements': None, **changes}

    def assert_status(self, status, code, *, run=RUN, **body):
        with self.assertRaises(PrototypeRunError) as context:
            self.jobs.submit(run, self.body(**body))
        self.assertEqual((context.exception.status_code, context.exception.code), (status, code))

    def await_job(self, job_id=REFRESH):
        with self.jobs.lock:
            running = self.jobs.active
        if running is not None:
            running[1].join(timeout=5)
            self.assertFalse(running[1].is_alive())
        return self.jobs.get(RUN, job_id)

    def test_whole_refresh_normalizes_all_geometry_freezes_current_facts_and_is_idempotent(self):
        source = self.publish_source()
        original = {path: path.read_bytes() for path in source.rglob('*.json')}
        accepted = self.jobs.submit(RUN, self.body())
        self.assertEqual(accepted['source_job_id'], SOURCE)
        self.assertIs(accepted['measurement'], True)
        completed = self.await_job()
        self.assertEqual(completed['state'], 'completed')
        call = self.facts.call_args
        self.assertIs(call.kwargs['include_reference'], True)
        self.replay.assert_called_once()
        self.controller.start.assert_not_called()
        self.assertEqual({path: path.read_bytes() for path in source.rglob('*.json')}, original)
        output = json.loads((source.parent / REFRESH / 'files' / 'manifest.json').read_bytes())
        self.assertEqual(output['summary']['reviewed_tracks'], 1)
        self.assertEqual(output['provenance']['facts_sha256'], CURRENT_FACTS)
        self.assertEqual(output['provenance']['measurement_config']['lines'][0]['name'], 'North gate')
        manifest_hash = sha256(original[source / 'files' / 'manifest.json']).hexdigest()
        self.assertEqual(output['provenance']['refresh_source'], {'job_id': SOURCE, 'manifest_sha256': manifest_hash})
        with (source.parent / REFRESH / 'files' / 'measurement_events.csv').open(encoding='utf-8-sig') as handle:
            self.assertEqual(next(csv.DictReader(handle))['study_class'], 'LV')
        self.jobs.submit(RUN, self.body(operation_id=CHAIN, source_job_id=REFRESH, start_us=0, end_us=NATIVE_END))
        self.assertEqual(self.await_job(CHAIN)['state'], 'completed')
        (source / 'request.json').write_text('{}', encoding='utf-8')
        self.assertEqual(self.jobs.submit(RUN, self.body()), completed)
        self.assert_status(409, 'recording_report_operation_conflict', source_job_id=CHAIN)
        self.assertEqual({row['job_id'] for row in self.jobs.preview(RUN, None, None)['jobs']}, {REFRESH, CHAIN})
        with self.assertRaisesRegex(PrototypeRunError, 'recording_report_job_integrity_conflict'):
            self.jobs.get(RUN, SOURCE)

    def test_trimmed_source_requires_exact_explicit_range(self):
        self.publish_source(10, 90)
        self.assert_status(409, 'recording_report_source_scope_conflict')
        self.assert_status(409, 'recording_report_source_scope_conflict', start_us=10, end_us=91)
        self.jobs.submit(RUN, self.body(start_us=10, end_us=90))
        actual = self.await_job()
        self.assertEqual((actual['state'], actual['start_us'], actual['end_us']), ('completed', 10, 90))

    def test_cross_run_and_invalid_refresh_combinations_are_rejected(self):
        self.publish_source()
        self.assert_status(404, 'recording_report_source_job_not_found', run=OTHER)
        self.assert_status(422, 'invalid_recording_report_source', source_job_id=None)
        self.assert_status(422, 'invalid_recording_report_source', measurements=self.config)
        self.assert_status(422, 'invalid_recording_report_source', operation_id=SOURCE)
        self.replay.assert_not_called()

    def test_unmeasured_or_unfinished_job_cannot_be_a_source(self):
        source = self.publish_source(measured=False)
        self.assert_status(409, 'recording_report_source_job_unavailable')
        job = json.loads((source / 'job.json').read_bytes())
        job.update(measurement=True, state='running')
        _write(source / 'job.json', job)
        self.assert_status(409, 'recording_report_source_job_unavailable')
        self.replay.assert_not_called()

    def test_source_receipt_manifest_scope_and_geometry_disagreements_fail_closed(self):
        source = self.publish_source()
        request = source / 'request.json'
        manifest = source / 'files' / 'manifest.json'
        job = source / 'job.json'
        request_bytes, manifest_bytes, job_bytes = (path.read_bytes() for path in (request, manifest, job))
        request.write_text('{}', encoding='utf-8')
        self.assert_status(409, 'recording_report_source_integrity_conflict')
        request.write_bytes(request_bytes)
        manifest.write_bytes(manifest_bytes + b' ')
        self.assert_status(409, 'recording_report_source_integrity_conflict')
        for path, new_value in [
            (('scope', 'whole'), False),
            (('provenance', 'session_id'), 'other-session'),
            (('provenance', 'measurement_source', 'geometry_sha256'), '0' * 64),
        ]:
            with self.subTest(path=path):
                altered = json.loads(manifest_bytes)
                parent = altered
                for component in path[:-1]:
                    parent = parent[component]
                parent[path[-1]] = new_value
                _write(manifest, altered)
                receipt = json.loads(job_bytes)
                data = manifest.read_bytes()
                receipt['files'][0].update(bytes=len(data), sha256=sha256(data).hexdigest())
                _write(job, receipt)
                self.assert_status(409, 'recording_report_source_integrity_conflict')
        self.replay.assert_not_called()

    def test_replay_cannot_publish_if_trajectory_or_current_preview_changed(self):
        self.publish_source()
        self.jobs.submit(RUN, self.body(expected_facts_sha256=SOURCE_FACTS))
        self.assertEqual(self.await_job()['error'], 'recording_report_preview_changed')
        self.replay.assert_not_called()
        self.proof['trajectory_sha256'] = '1' * 64
        self.jobs.submit(RUN, self.body(operation_id=CHAIN))
        failure = self.await_job(CHAIN)
        self.assertEqual((failure['state'], failure['error'], failure['files']),
                         ('failed', 'recording_report_source_integrity_conflict', []))
        self.writer.assert_not_called()

    def test_replay_cannot_publish_if_event_or_coverage_rows_differ(self):
        self.publish_source()

        def altered_replay(*args, **kwargs):
            result = self.replay_measurements(*args, **kwargs)
            result['events'][0]['source_track_id'] = 13
            return result

        self.replay.side_effect = altered_replay
        self.jobs.submit(RUN, self.body())
        self.assertEqual(self.await_job()['error'], 'recording_report_source_integrity_conflict')
        self.replay.side_effect = self.replay_measurements
        archived = self.root / 'data' / 'recording-reports' / RUN / SOURCE / 'files' / 'measurement_coverage.csv'
        archived.write_bytes(archived.read_bytes().replace(b'complete', b'altered!'))
        self.jobs.submit(RUN, self.body(operation_id=CHAIN))
        self.assertEqual(self.await_job(CHAIN)['error'], 'recording_report_source_integrity_conflict')
        self.writer.assert_not_called()

    def test_polling_waits_for_the_worker_receipt_replace(self):
        self.publish_source()
        replacing, allow_replace, reading, finished = Event(), Event(), Event(), Event()
        observed = []

        def write_while_polling(path, job):
            if path.name == 'job.json' and job.get('state') == 'running' and job.get('stage') == 'freeze_tracks':
                replacing.set()
                self.assertTrue(allow_replace.wait(3))
            return _atomic(path, job)

        def read_current_job():
            reading.set()
            try:
                observed.append(self.jobs.get(RUN, REFRESH)['state'])
            finally:
                finished.set()

        with patch('traffic_api.recording_report_api._atomic', side_effect=write_while_polling):
            self.jobs.submit(RUN, self.body())
            reader = Thread(target=read_current_job)
            try:
                self.assertTrue(replacing.wait(3))
                reader.start()
                self.assertTrue(reading.wait(3))
                self.assertFalse(finished.wait(.05))
            finally:
                allow_replace.set()
                if reader.ident is not None:
                    reader.join(timeout=3)
            self.assertEqual(self.await_job()['state'], 'completed')
        self.assertTrue(finished.is_set())
        self.assertEqual(len(observed), 1)
        self.assertIn(observed[0], ('running', 'completed'))
