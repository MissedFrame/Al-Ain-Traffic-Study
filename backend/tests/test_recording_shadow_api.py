"""Read-only production binding and exclusive execution of dashboard shadow jobs."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from traffic_api.live_frame_protocol import AnalysisSlot
from traffic_api.prototype_run_controller import PrototypeRunError
from traffic_api.recording_shadow_api import RecordingShadowJobs


class RecordingShadowJobTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.run_id = str(uuid4())
        self.run = {'recording_pilot_policy': 'uvh26', 'input_sha256': 'a' * 64, 'final_status_sha256': 'b' * 64}
        self.reports = SimpleNamespace(_binding=lambda *args, **kwargs: (self.run, 'Fixture'),
            preview=lambda *args: {'automatic_classification': {'policy_id': 'uvh26_saved_track_v1'}},
            _directory=lambda _: self.root)

    def test_reconciles_running_request_with_exclusive_analysis_slot(self):
        begin, release = Event(), Event()

        def run(run_id, destination, cancelled):
            begin.set()
            release.wait(timeout=5)

        slot = AnalysisSlot()
        jobs = RecordingShadowJobs(reports=self.reports, slot=slot, runner=run, output=self.root)
        try:
            self.assertEqual(jobs.start(self.run_id), {'state': 'running'})
            self.assertTrue(begin.wait(timeout=2))
            self.assertEqual(jobs.start(self.run_id), {'state': 'running'})
            self.assertEqual(len(slot.snapshot()), 1)
            with self.assertRaisesRegex(PrototypeRunError, 'analysis_busy'):
                jobs.start(str(uuid4()))
        finally:
            release.set()
            jobs.close()
        self.assertEqual(slot.snapshot(), ())

    def test_reopens_result_only_for_the_bound_production_receipt(self):
        jobs = RecordingShadowJobs(reports=self.reports, slot=AnalysisSlot(), runner=None, output=self.root)
        destination = self.root / self.run_id
        destination.mkdir()
        (destination / 'tracks.csv').write_text('track_id\n', encoding='utf-8')
        counts = {'LV': 1, 'MV': 0, 'HV': 0, 'MC': 0, 'UNKNOWN': 0}
        summary = {'run_id': self.run_id, 'source_sha256': 'a' * 64, 'production_receipt_sha256': 'c' * 64,
                   'track_count': 1, 'counts': {'production': counts, 'shadow': counts},
                   'production_replay': {'seconds': 2, 'frames': 12, 'changed_saved_decisions': 0},
                   'decode_and_inference_seconds': 1, 'first_frames': 5, 'recovery_frames': 1,
                   'production_unknown_shadow_classified': 0, 'production_classified_shadow_unknown': 0,
                   'changed_class_when_both': 0}
        (destination / 'summary.json').write_text(json.dumps(summary), encoding='utf-8')
        payload = {'final_status_sha256': 'b' * 64, 'rows': [{'study_class': 'LV'}]}
        with patch('traffic_api.recording_shadow_api._read_pilot', return_value=(payload, 'c' * 64)):
            status = jobs.start(self.run_id)
            self.assertEqual(status['state'], 'completed')
            self.assertEqual((status['production_frames'], status['shadow_frames']), (12, 6))
            self.assertEqual(jobs.download(self.run_id).path, destination / 'tracks.csv')
        with patch('traffic_api.recording_shadow_api._read_pilot', return_value=(payload, 'd' * 64)):
            self.assertEqual(jobs.status(self.run_id), {'state': 'unavailable'})
