"""A comparison cannot promote its own observations to supervised labels."""

import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from dataset_tools.validation import file_sha256
from study_classification.comparison_training import comparison_training
from training_tools.review import REVIEW_COLUMNS


class ComparisonTrainingTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.clip = self.base / 'private.bin'
        self.clip.write_bytes(b'synthetic source')
        self.output = self.base / 'review'
        self.session = str(uuid4())
        self.replay = self.base / self.session
        self.replay.mkdir()
        self.events = self.replay / 'events.json'
        self.trace = self.replay / 'observations.ndjson'
        self.summary = self.replay / 'summary.json'
        objects = [dict(track_id=f'{self.session}:{key}', box=[.1, .1, .4, .7],
                        observed=True, confirmed=True) for key in (1, 2, 3)]
        self.trace.write_text(json.dumps(dict(
            type='frame', frame_id=1, objects=objects, width=640, height=360,
            session_id=self.session, source_time=dict(epoch='a', relative_seconds=0))) + '\n')
        events = [dict(track_id=f'{self.session}:{key}', last_estimate=label)
                  for key, label in [(1, 'LV'), (1, 'LV'), (2, 'UNKNOWN'), (3, 'UNSAMPLED')]]
        self.events.write_text(json.dumps(events))
        self.summary.write_text(json.dumps(dict(
            session=self.session, mode='gpu', final_state='stopped', test_only=True, limited=False,
            source_frames=1, processed=1, replaced=0, metrics={'errors': 0},
            final_event_classes={'LV': 2, 'UNKNOWN': 1, 'UNSAMPLED': 1},
            source_sha256=file_sha256(self.clip), events_sha256=file_sha256(self.events),
            observations_sha256=file_sha256(self.trace))))

    def test_worksheet_blind_unique_and_training_blocked(self):
        with patch('study_classification.comparison_training.subprocess.run') as launch:
            report = comparison_training(self.replay, self.clip, self.output)
        launch.assert_not_called()
        self.assertEqual(report['status'], 'blocked')
        self.assertEqual(report['reason'], 'calibrated_run_required')
        self.assertEqual(report['unresolved_tracks'], 2)
        self.assertEqual(report['tracks_scored'], 0)
        with (self.output / report['worksheet']).open() as f:
            reader = csv.DictReader(f)
            self.assertEqual(tuple(reader.fieldnames), REVIEW_COLUMNS)
            rows = list(reader)
        self.assertEqual({r['source_track_id'] for r in rows}, {'1', '2', '3'})
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(not r[k] for r in rows for k in REVIEW_COLUMNS[-3:]))
        self.assertNotIn(self.session, json.dumps(report))
        self.assertIsNone(report['opinions'])

    def test_selective_scope_no_accepted_track_and_no_private_diagnostics(self):
        with patch('study_classification.comparison_training.ROOT', self.base), \
             patch('study_classification.comparison_training._score',
                   side_effect=ValueError('Secret value')) as score:
            venv = self.base / 'vision-training/.venv'
            venv.mkdir(parents=True)
            (venv / 'pyvenv.cfg').touch()
            report = comparison_training(self.replay, self.clip, self.output, run=self.base / 'secret')
        self.assertEqual(score.call_args.args[-1], {2, 3})
        self.assertEqual(report['status'], 'blocked')
        self.assertEqual(report['reason'], 'local_review_unavailable')
        self.assertNotIn('secret', json.dumps(report).lower())
        self.assertTrue((self.output / report['worksheet']).exists())
        self.assertIsNone(report['opinions'])

    def test_reject_partial_or_changed_evidence_before_output(self):
        original = self.summary.read_bytes()
        for change in ({'limited': True}, {'test_only': False}, {'final_state': 'running'},
                       {'processed': 2}, {'final_event_classes': {}}, {'metrics': {'errors': 1}}):
            with self.subTest(change=change):
                self.summary.write_text(json.dumps({**json.loads(original), **change}))
                result = comparison_training(self.replay, self.clip, self.output)
                self.assertEqual(result['status'], 'error')
                self.assertFalse(self.output.exists())
        self.summary.write_bytes(original)
        for file in (self.clip, self.trace, self.events):
            original = file.read_bytes()
            file.write_bytes(original + b' ')
            result = comparison_training(self.replay, self.clip, self.output)
            self.assertEqual(result['status'], 'error')
            self.assertFalse(self.output.exists())
            file.write_bytes(original)

    def test_never_overwrite_a_reviewed_sheet(self):
        self.output.mkdir()
        worksheet = self.output / 'blind_review.csv'
        worksheet.write_bytes(b'owner annotations')
        result = comparison_training(self.replay, self.clip, self.output)
        self.assertEqual(result['status'], 'error')
        self.assertIsNone(result['worksheet'])
        self.assertEqual(worksheet.read_bytes(), b'owner annotations')
