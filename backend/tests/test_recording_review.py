"""Admitted native timestamps, scoped representative observations and read-only cache use."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from traffic_api.prototype_run_controller import PrototypeRunError
from traffic_api.recording_report_api import RecordingReportJobs
from traffic_api.recording_review import RecordingReview, create_recording_review_router
from test_recording_measurements import Fixture, RUN, SESSION, TRACK


class RecordingReviewTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.recording = Fixture(root, [.5] * 88)
        private = root / 'studio'
        target = private / 'runs' / RUN
        target.parent.mkdir(parents=True)
        self.recording.directory.rename(target)
        self.recording.directory = target
        self.project = root / 'project'
        self.project.mkdir()
        self.cache = self.project / 'data' / 'recording-reports' / RUN / 'trajectory-cache'
        self.recording.cache = self.cache
        self.timeline = {
            'method': 'retained_stream_start',
            'input_sha256': self.recording.input_sha,
            'metadata_sha256': 'a' * 64,
            'media_zero_pts': 15,
            'time_base_num': 1,
            'time_base_den': 1_000_000,
            'width': 1920,
            'height': 1080,
        }
        item = SimpleNamespace(input_sha256=self.recording.input_sha, label='Test traffic',
                               timeline_binding=lambda: self.timeline)
        self.controller = SimpleNamespace(private_root=private, resolve_recording_report=self._resolve,
                                          recording_imports={self.recording.run['input_id']: item})
        self.review = RecordingReview(controller=self.controller, session_factory=None, project_root=self.project)
        app = FastAPI()
        app.include_router(create_recording_review_router(controller=self.controller,
                           session_factory=None, project_root=self.project, require_read=self._read, review=self.review))
        self.client = TestClient(app, headers={'x-test-owner': '1'})
        self.addCleanup(self.client.close)
        facts = patch('traffic_api.recording_review.recording_facts', return_value={
            'summary': {'last_frame_id': self.recording.frames}, 'reference_tracks': self.recording.tracks,
        })
        self.facts = facts.start()
        self.addCleanup(facts.stop)
        self.url = f'/api/prototype/runs/{RUN}'

    def _resolve(self, run_id):
        if run_id != RUN:
            raise PrototypeRunError(404, 'recording_not_found')
        return self.recording.run

    @staticmethod
    def _read(request: Request):
        if request.headers.get('x-test-owner') != '1':
            raise PrototypeRunError(403, 'test_owner_only')

    def _prepare(self):
        self.cache.mkdir(parents=True)
        self.recording.measure()

    def _window(self, number):
        return self.client.get(self.url + '/tracking-window', params={'window': number})

    def test_bounded_half_open_windows_and_confirmed_observed_objects(self):
        # Include a predicted frame and a real but unconfirmed observation in window 0.
        self.recording.rows[3]['objects'][0]['observed'] = False
        self.recording.write_log()
        self._prepare()
        first = self._window(0)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.headers['cache-control'], 'private, no-store')
        self.assertEqual(first.headers['x-content-type-options'], 'nosniff')
        body = first.json()
        self.assertEqual((body['session_id'], body['input_sha256'], body['source_epoch'],
                          body['media_zero_pts'], body['time_base_den']),
                         (SESSION, self.recording.input_sha, self.recording.epoch, 15, 1_000_000))
        self.assertEqual([frame['frame_id'] for frame in body['frames']], list(range(1, 41)))
        self.assertEqual(body['frames'][0]['objects'], [])
        self.assertEqual(body['frames'][2]['objects'], [])
        self.assertEqual(body['frames'][1]['objects'][0]['source_track_id'], 1)
        later = self._window(1).json()
        self.assertEqual((later['frames'][0]['frame_id'], later['frames'][0]['pts']), (41, 4_000_015))
        self.assertEqual((later['frames'][-1]['frame_id'], later['frames'][-1]['pts']), (80, 7_900_015))
        self.assertEqual(self._window(397).json()['frames'], [])
        self.facts.assert_called_once()

    def test_target_anchors_to_a_durable_known_track(self):
        self._prepare()
        answer = self.client.get(self.url + '/tracking-target/' + TRACK).json()
        self.assertEqual((answer['track_id'], answer['source_track_id'], answer['frame']['frame_id']),
                         (TRACK, 1, 44))
        self.assertEqual(answer['frame']['objects'][0]['box'][3], .5)
        unknown = self.client.get(self.url + '/tracking-target/00000000-0000-4000-8000-000000000099')
        self.assertEqual(unknown.status_code, 404)
        self.facts.assert_called_once()

    def test_unprepared_and_unknown_target_never_build_or_write_trajectory(self):
        with patch('traffic_api.recording_measurements._write_projection') as project:
            missing = self._window(0)
            self.assertEqual((missing.status_code, missing.json()['detail']['code']),
                             (409, 'recording_tracking_index_unprepared'))
            self.assertFalse((self.project / 'data').exists())
            unknown = self.client.get(self.url + '/tracking-target/00000000-0000-4000-8000-000000000099')
            self.assertEqual((unknown.status_code, unknown.json()['detail']['code']),
                             (404, 'recording_tracking_target_not_found'))
            self.cache.mkdir(parents=True)
            self.assertEqual(self._window(0).json()['detail']['code'], 'recording_tracking_index_unprepared')
            self.assertEqual(list(self.cache.iterdir()), [])
            project.assert_not_called()

    def test_completion_prepares_review_before_classification_or_report_preview(self):
        status_file = self.recording.directory / 'status.json'
        sealed = status_file.read_bytes()
        reports = RecordingReportJobs(project_root=self.project, controller=self.controller, session_factory=None)
        scope = {'start_us': 0, 'end_us': self.recording.times[-1] + 1,
                 'observed_end_us': self.recording.times[-1], 'whole': True, 'partial': False}

        def select_facts(sessions, run, *, start_us, end_us, include_reference, observe):
            self.assertIsNone(sessions)
            self.assertEqual((run, start_us, end_us), (self.recording.run, None, None))
            self.assertTrue(include_reference)
            admitted = observe(self.recording.tracks, scope, self.recording.frames)
            self.assertEqual(admitted['observed_frames'], self.recording.frames)
            return {'summary': {'motor_vehicle_tracks': 1}, 'scope': scope,
                    'tracks': self.recording.tracks, 'reference_tracks': self.recording.tracks}

        def run_pilot(directory, trajectory, facts, cancelled):
            self.assertEqual(directory, self.recording.directory)
            self.assertEqual(trajectory.parent, self.cache)
            self.assertTrue(trajectory.is_file())
            self.assertIs(facts['reference_tracks'], self.recording.tracks)
            self.assertFalse(cancelled())
            answer = self.client.get(self.url + '/tracking-target/' + TRACK)
            self.assertEqual(answer.status_code, 200)
            self.assertEqual(answer.json()['frame']['objects'][0]['source_track_id'], 1)

        pilot = Mock(side_effect=run_pilot)
        cancelled = lambda: False
        self.assertFalse(self.cache.exists())
        (self.project / 'data').mkdir()
        with patch('traffic_api.recording_report_api.recording_facts', side_effect=select_facts):
            # The model double did not publish a receipt, so Review succeeds but classes stay unavailable.
            classification = reports.prepare_recording(RUN, cancelled=cancelled,
                prepare_review=lambda run_id: self.review.prepare(run_id, cancelled=cancelled), pilot_runner=pilot)
        self.assertEqual(classification, 'unavailable')
        pilot.assert_called_once()
        self.assertEqual(self._window(0).status_code, 200)
        self.assertEqual(reports.list(RUN), [])
        self.assertEqual(status_file.read_bytes(), sealed)

        with patch('traffic_api.recording_report_api.recording_facts', side_effect=select_facts), \
                patch('traffic_api.recording_report_api.classification_snapshot',
                      side_effect=[({'state': 'unavailable'}, None), ({'state': 'exploratory'}, 'a' * 64)]):
            outcome = reports.prepare_recording(RUN, cancelled=cancelled,
                pilot_runner=Mock(side_effect=OSError('Cleaning up after publication failed')))
        self.assertEqual(outcome, 'exploratory')
        self.assertEqual(status_file.read_bytes(), sealed)

    def test_compact_bytes_and_media_dimensions_fail_closed(self):
        self._prepare()
        self.timeline['width'] = 640
        conflict = self._window(0)
        self.assertEqual((conflict.status_code, conflict.json()['detail']['code']),
                         (409, 'recording_tracking_evidence_conflict'))
        self.timeline['width'] = 1920
        self.assertEqual(self._window(0).status_code, 200)
        compact, = self.cache.glob('*.ndjson')
        lines = compact.read_bytes().splitlines(keepends=True)
        tampered = json.loads(lines[1])
        tampered[3][0][2][0] = .33
        lines[1] = json.dumps(tampered).encode('ascii') + b'\n'
        compact.write_bytes(b''.join(lines))
        self.assertEqual(self._window(0).json()['detail']['code'], 'recording_tracking_evidence_conflict')

    def test_read_dependency_query_validation_and_response_bound(self):
        self._prepare()
        denied = self.client.get(self.url + '/tracking-window?window=0', headers={'x-test-owner': '0'})
        self.assertEqual((denied.status_code, denied.headers['x-content-type-options']), (403, 'nosniff'))
        self.assertEqual(self.client.get(self.url + '/tracking-window?window=1&window=0').status_code, 422)
        self.assertEqual(self._window(-1).status_code, 422)
        with patch('traffic_api.recording_review._MAX_FRAMES', 20):
            oversized = self._window(0)
        self.assertEqual((oversized.status_code, oversized.json()['detail']['code']),
                         (413, 'recording_tracking_window_too_large'))
