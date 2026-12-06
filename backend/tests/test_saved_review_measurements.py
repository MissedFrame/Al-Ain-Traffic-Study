from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from study_tools.contracts import digest
from traffic_api.recording_report_api import RecordingReportJobs


class SavedReviewMeasurementsTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.project = Path(temporary.name).resolve()
        self.run = {'run_id': str(uuid4()), 'session_id': str(uuid4()), 'input_sha256': '1' * 64,
                    'run_manifest_sha256': '2' * 64, 'final_status_sha256': '3' * 64}
        self.jobs = RecordingReportJobs(project_root=self.project, controller=SimpleNamespace(), session_factory=None)
        binding = patch.object(self.jobs, '_binding', return_value=(self.run, 'recording.mp4'))
        binding.start()
        self.addCleanup(binding.stop)

    def make_job(self, kind, count, *, verified=True, foreign=False):
        job_id = str(uuid4())
        parent = self.jobs.root / self.run['run_id'] / job_id
        path = parent / 'files' / 'manifest.json'
        path.parent.mkdir(parents=True)
        scope = {'start_us': 0, 'end_us': 900_000_000, 'whole': True}
        summary = dict(passages=[], turns=[], speeds=[])
        summary[kind].append({'line_or_route': 'test geometry', 'direction': 'through', 'count': count,
                              'status': 'observed'})
        source = {**self.run, 'selected_start_us': 0, 'selected_end_us': 900_000_000, 'geometry_sha256': '4' * 64}
        if foreign:
            source['input_sha256'] = '5' * 64
        manifest = {'schema_version': 1, 'report_type': 'recording_analysis', 'field_accepted': False,
                    'scope': scope, 'provenance': {**self.run, 'measurement_source': source},
                    'measurement_summary': summary}
        original = json.dumps(manifest).encode()
        path.write_bytes(original if verified else original + b' ')
        request = {'start_us': None, 'end_us': None, 'measurements': {}}
        (parent / 'request.json').write_text(json.dumps(request), encoding='utf-8')
        job = {'run_id': self.run['run_id'], 'job_id': job_id, **scope, 'state': 'completed', 'measurement': True,
               'request_sha256': digest(request), 'measurement_summary': summary,
               'created_at': '2026-01-01T00:00:00+00:00',
               'files': [{'name': path.name, 'bytes': len(original), 'sha256': sha256(original).hexdigest()}]}
        (parent / 'job.json').write_text(json.dumps(job), encoding='utf-8')
        return job_id

    def test_different_geometry_jobs_stay_separate_and_keep_measured_zero(self):
        line = self.make_job('passages', 0)
        route = self.make_job('turns', 187)
        payload = self.jobs.saved_measurements(self.run['run_id'])
        cards = {item['job_id']: item['measurement_summary'] for item in payload['measurements']}
        self.assertEqual(len(cards), 2)
        self.assertEqual(cards[line]['passages'][0]['count'], 0)
        self.assertEqual(cards[line]['turns'], [])
        self.assertEqual(cards[route]['turns'][0]['count'], 187)
        self.assertEqual(cards[route]['passages'], [])

    def test_unsealed_or_mismatched_jobs_do_not_hide_a_valid_report(self):
        self.make_job('turns', 9, verified=False)
        self.make_job('turns', 8, foreign=True)
        good = self.make_job('passages', 211)
        payload = self.jobs.saved_measurements(self.run['run_id'])
        self.assertEqual([item['job_id'] for item in payload['measurements']], [good])
        self.assertEqual(payload['unverified_jobs'], 2)
