from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path, PureWindowsPath
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import unquote, urlsplit
from uuid import UUID, uuid4
from xml.etree import ElementTree

from openpyxl import load_workbook
from reportlab import rl_config
from sqlalchemy import Column, MetaData, Table, create_engine, update
from sqlalchemy.orm import sessionmaker

from dataset_tools.capture_classes import DEFAULT_CAPTURE_TAXONOMY, NO_CAPTURE_CLASS, load_capture_taxonomy
from test_recording_measurements import Fixture as TrajectoryFixture
from traffic_api.models import AnalysisSession, ModelVersion, OperatorReview, VehicleTrack
from traffic_api.recording_report import (OBSERVED_FACTS_MODE, ObservedRecordingFacts,
    RecordingReportError, _digest, _readonly_index_uri, recording_facts, write_recording_package)


def _fixture_table(schema, model, names):
    table = model.__table__
    return Table(table.name, schema, *(Column(key, table.c[key].type) for key in names.split()))


class RecordingReportTests(unittest.TestCase):
    def test_gap_marks_only_the_affected_minute_and_never_totals_incomplete_classes(self):
        from traffic_api.recording_measurements import _elapsed_coverage
        from traffic_api.recording_report import _measurement_class_rows, _minute_counts, _sections

        spans = [(0, 65_000_000), (67_000_000, 180_000_000)]
        measurement = dict(
            events=[dict(kind='passage', line_or_route='A', direction='in', study_class=code,
                         elapsed_us=3_000_000 + i) for i, code in enumerate(('LV', 'HV', 'MV', 'MC', None))],
            coverage=_elapsed_coverage(spans, 0, 180_000_000),
            minute_coverage=_elapsed_coverage(spans, 0, 180_000_000, width_us=60_000_000),
            summaries=dict(passages=[dict(line_or_route='A', direction='in', status='partial_observation', count=5)],
                           turns=[], speeds=[]))
        minutes = _minute_counts(measurement)
        self.assertEqual([r[-2:] for r in minutes if r[-3] == 'LV'],
                         [(1, 'observed'), (None, 'incomplete'), (0, 'observed')])
        sections = _sections({'summary': {'track_totals_availability': 'unavailable'}}, {}, measurement,
                             list(_measurement_class_rows(measurement)), minutes)
        self.assertEqual([row[-1] for row in sections[0]['rows'][:4]], [5, None, 0, None])
        self.assertEqual(sections[1]['rows'][0][3:], (1, 1, 1, 1, 1, None))
        measurement['minute_coverage'][0]['observed_us'] -= 1
        with self.assertRaises(RecordingReportError):
            _minute_counts(measurement)

    def setUp(self):
        source_start = datetime(2000, 1, 1, tzinfo=timezone.utc)
        camera, session, model = uuid4(), uuid4(), uuid4()
        schema = MetaData()
        self.session_table = _fixture_table(schema, AnalysisSession,
            'id camera_id model_version_id ended_at last_frame_id')
        model_table = _fixture_table(schema, ModelVersion, 'id weights_sha256')
        self.model_table = model_table
        self.track_table = _fixture_table(schema, VehicleTrack,
            'id camera_id session_id model_version_id source_track_id observed_label started_at last_seen_at '
            'first_frame_id last_frame_id observation_count')
        self.review_table = _fixture_table(schema, OperatorReview, 'track_id review_revision study_class status entry_origin')
        self.engine = create_engine('sqlite://')
        self.addCleanup(self.engine.dispose)
        self.sessions = sessionmaker(bind=self.engine)
        self.run = {'run_id': str(uuid4()), 'camera_id': str(camera), 'session_id': str(session),
                    'model_id': str(model), 'model_sha256': 'a' * 64, 'input_id': 'import-example',
                    'input_sha256': 'b' * 64, 'config_sha256': 'c' * 64, 'final_status_sha256': 'd' * 64,
                    'run_manifest_sha256': 'e' * 64, 'state': 'completed', 'drain_state': 'drained',
                    'accepted_frames': 100, 'processed_frames': 100, 'rejected_frames': 0, 'persisted_tracks': 4,
                    'journal_pending': 0, 'observed_start': source_start.isoformat(),
                    'observed_end': (source_start + timedelta(seconds=61)).isoformat()}

        def track(index, label, start, end, **changes):
            return {'id': uuid4(), 'camera_id': camera, 'session_id': session, 'model_version_id': model,
                    'source_track_id': index, 'observed_label': label, 'observation_count': 2,
                    'started_at': source_start + timedelta(microseconds=start),
                    'last_seen_at': source_start + timedelta(microseconds=end),
                    'first_frame_id': 4, 'last_frame_id': 100, **changes}

        self.tracks = [track(1, 'car', 0, 1_500_000), track(2, 'truck', 1_000_000, 61_000_000),
                       track(3, 'person', 1_544_000, 1_750_000), track(4, 'bus', 60_500_000, 60_500_000)]
        excluded = [track(5, 'car', 0, 50, session_id=uuid4()),
                    track(6, 'car', 0, 50, camera_id=uuid4()),
                    track(7, 'car', 0, 50, model_version_id=uuid4()),
                    track(0, 'car', 0, 50)]
        with self.engine.begin() as db:
            schema.create_all(db)
            db.execute(model_table.insert(), {'id': model, 'weights_sha256': 'a' * 64})
            db.execute(self.session_table.insert(), {'id': session, 'camera_id': camera, 'model_version_id': model,
                       'ended_at': source_start + timedelta(seconds=63), 'last_frame_id': 100})
            db.execute(self.track_table.insert(), [*self.tracks, *excluded])
            db.execute(self.review_table.insert(), [
                {'track_id': self.tracks[0]['id'], 'review_revision': 1, 'status': 'assigned',
                 'study_class': 'LV', 'entry_origin': 'operator_entry'},
                {'track_id': self.tracks[0]['id'], 'review_revision': 2, 'status': 'unresolved',
                 'study_class': None, 'entry_origin': 'operator_entry'},
                {'track_id': self.tracks[1]['id'], 'review_revision': 1, 'status': 'assigned',
                 'study_class': 'HV', 'entry_origin': 'automated_walkthrough'},
                {'track_id': self.tracks[3]['id'], 'review_revision': 1, 'status': 'assigned',
                 'study_class': 'MV', 'entry_origin': 'operator_entry'},
                {'track_id': self.tracks[3]['id'], 'review_revision': 2, 'status': 'assigned',
                 'study_class': 'HV', 'entry_origin': 'synthetic_fixture'},
            ])

    def test_snapshot_scopes_to_durable_run_and_latest_review_heads(self):
        full = recording_facts(self.sessions, self.run)
        self.assertEqual(full['scope']['end_us'], 61_000_001)
        self.assertTrue(full['scope']['whole'])
        self.assertEqual([row['source_track_id'] for row in full['tracks']], [1, 2, 3, 4])
        self.assertEqual(full['summary']['motor_vehicle_tracks'], 3)
        self.assertEqual(full['summary']['reviewed_tracks'], 2)
        self.assertEqual(full['summary']['unreviewed_tracks'], 2)
        self.assertEqual(full['summary']['study_classes'], {'LV': 0, 'MV': 1, 'HV': 0, 'MC': 0})
        self.assertEqual(full['summary']['unresolved_reviews'], 1)
        self.assertEqual(full['tracks'][0]['review_revision'], 2)
        self.assertIsNone(full['tracks'][0]['study_class'])
        self.assertEqual(full['tracks'][1]['review_status'], 'unreviewed')
        self.assertIsNone(full['tracks'][1]['study_class'])
        self.assertIsNone(full['tracks'][1]['review_origin'])
        self.assertIsNone(full['tracks'][1]['review_revision'])
        self.assertEqual(full['tracks'][3]['review_origin'], 'operator_entry')
        self.assertEqual(full['tracks'][3]['review_revision'], 1)
        self.assertEqual(full['tracks'][3]['study_class'], 'MV')
        self.assertEqual([(row['track_starts'], row['motor_vehicle_track_starts']) for row in full['intervals']],
                         [(3, 2), (1, 1)])

    def test_only_effective_operator_decisions_change_the_snapshot_digest(self):
        before = recording_facts(self.sessions, self.run)
        newest = {'track_id': self.tracks[0]['id'], 'review_revision': 3, 'status': 'assigned',
                  'study_class': 'HV', 'entry_origin': 'synthetic_fixture'}
        with self.engine.begin() as db:
            db.execute(self.review_table.insert(), newest)
        self.assertEqual(before, recording_facts(self.sessions, self.run))
        with self.engine.begin() as db:
            db.execute(self.review_table.insert(), {**newest, 'review_revision': 4, 'entry_origin': 'operator_entry'})
        after = recording_facts(self.sessions, self.run)
        self.assertNotEqual(before['facts_sha256'], after['facts_sha256'])
        self.assertEqual(after['summary']['study_classes'], {'LV': 0, 'MV': 1, 'HV': 1, 'MC': 0})
        self.assertEqual(after['tracks'][0]['review_revision'], 4)

    def test_half_open_trim_and_full_replay_reference_share_snapshot(self):
        scope = {'start_us': 1_500_000, 'end_us': 1_544_000}
        ordinary = recording_facts(self.sessions, self.run, **scope)
        replay = recording_facts(self.sessions, self.run, **scope, include_reference=True)
        self.assertEqual(ordinary['facts_sha256'], replay['facts_sha256'])
        self.assertEqual([row['source_track_id'] for row in replay['reference_tracks']], [1, 2, 3, 4])
        self.assertEqual(replay['reference_tracks'][3]['study_class'], 'MV')
        self.assertIsNone(replay['reference_tracks'][1]['study_class'])
        self.assertEqual([row['source_track_id'] for row in ordinary['tracks']], [1, 2])
        self.assertEqual(ordinary['summary']['carry_in_tracks'], 2)
        self.assertEqual(ordinary['intervals'][0]['track_starts'], 0)
        final = recording_facts(self.sessions, self.run, start_us=61_000_000)
        self.assertEqual([row['source_track_id'] for row in final['tracks']], [2])

    def test_requires_closed_bound_run_and_valid_range(self):
        for state in ('failed', 'running'):
            with self.assertRaisesRegex(RecordingReportError, 'requires_drained_import'):
                recording_facts(self.sessions, {**self.run, 'state': state})
        for end_us in (False, 0, 61_000_002):
            with self.assertRaisesRegex(RecordingReportError, 'range_outside_analyzed_video'):
                recording_facts(self.sessions, self.run, end_us=end_us)
        with self.assertRaisesRegex(RecordingReportError, 'requires_drained_import'):
            recording_facts(self.sessions, {**self.run, 'journal_pending': None})
        with self.assertRaisesRegex(RecordingReportError, 'session_binding_conflict'):
            recording_facts(self.sessions, {**self.run, 'model_sha256': 'f' * 64})
        with self.engine.begin() as db:
            db.execute(update(self.session_table).values(last_frame_id=99))
        with self.assertRaisesRegex(RecordingReportError, 'session_binding_conflict'):
            recording_facts(self.sessions, self.run)

    def test_windows_guard_path_shape_and_readonly_connection(self):
        guarded = PureWindowsPath('C:/Al Ain/#temp/index.sqlite3')
        uri = _readonly_index_uri(guarded)
        self.assertEqual(PureWindowsPath(unquote(urlsplit(uri).path)), guarded)
        with TemporaryDirectory() as directory:
            path = Path(directory) / '#index.sqlite3'
            db = sqlite3.connect(path)
            db.execute('CREATE TABLE facts (id INTEGER PRIMARY KEY)')
            db.close()
            db = sqlite3.connect(_readonly_index_uri(path), uri=True)
            try:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM facts').fetchone(), (0,))
                with self.assertRaisesRegex(sqlite3.OperationalError, 'readonly'):
                    db.execute('INSERT INTO facts VALUES (1)')
            finally:
                db.close()

    def test_index_compares_fractional_pts_to_integer_trim_without_rounding_forward(self):
        objects = [[1, 'car', [.2, .3, .4, .5], True, True]]
        data = b''.join(json.dumps(row).encode('ascii') + b'\n' for row in (
            [15, 0, [], []], [18, 2, [], objects], [21, 3, [], []],
        ))
        source = {'frames': 3, 'trajectory_bytes': len(data), 'trajectory_sha256': hashlib.sha256(data).hexdigest(),
                  'first_pts': 15, 'last_elapsed_us': 3, 'time_base_num': 1, 'time_base_den': 2_000_000}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            compact = root / 'trajectory.ndjson'
            compact.write_bytes(data)
            ObservedRecordingFacts._publish(root / 'facts', compact, source, {1: {}}, {}, None)
            db = sqlite3.connect(_readonly_index_uri(root / 'facts' / 'index.sqlite3'), uri=True)
            try:
                self.assertEqual(db.execute('SELECT elapsed_us FROM frames ORDER BY frame_id').fetchall(),
                                 [(0,), (1,), (3,)])
                self.assertEqual(db.execute('SELECT elapsed_us FROM hits WHERE elapsed_us >= 1 AND elapsed_us < 2')
                                 .fetchall(), [(1,)])
            finally:
                db.close()

    @patch.object(rl_config, 'pageCompression', 0)
    def test_saved_native_observations_share_whole_trim_and_export_without_review(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            fixture = TrajectoryFixture(root, [.3, .3, .3, .3, .3])
            fixture.rows[3]['objects'][0]['observed'] = False
            for frame in fixture.rows[3:]:
                frame['objects'][0]['track_hits'] -= 1
            fixture.write_log()
            bound = fixture.run
            camera, session, model = (UUID(bound[key]) for key in ('camera_id', 'session_id', 'model_id'))
            first, last = (datetime.fromisoformat(bound[key]) for key in ('observed_start', 'observed_end'))
            track_id = UUID(fixture.tracks[0]['track_id'])
            with self.engine.begin() as db:
                db.execute(self.model_table.insert(), {'id': model, 'weights_sha256': bound['model_sha256']})
                db.execute(self.session_table.insert(), {'id': session, 'camera_id': camera,
                           'model_version_id': model, 'ended_at': last, 'last_frame_id': 5})
                db.execute(self.track_table.insert(), {'id': track_id, 'camera_id': camera, 'session_id': session,
                           'model_version_id': model, 'source_track_id': 1, 'observed_label': 'car',
                           'started_at': first, 'last_seen_at': last, 'first_frame_id': 1,
                           'last_frame_id': 5, 'observation_count': 4})

            def read(repository, **scope):
                def observe(rows, selection, last_frame):
                    return repository.select(fixture.directory, fixture.cache, bound, rows, selection)
                return recording_facts(self.sessions, bound, observe=observe, **scope)

            original = read(ObservedRecordingFacts())
            self.assertEqual(original['facts_mode'], OBSERVED_FACTS_MODE)
            self.assertEqual(original['summary']['observed_frames'], 5)
            self.assertEqual(original['summary']['motor_vehicle_tracks'], 1)
            self.assertEqual(original['summary']['unreviewed_tracks'], 1)
            self.assertEqual(original['intervals'][0]['motor_vehicle_track_starts'], 1)
            self.assertTrue((root / 'observed-facts-v1' / 'index.sqlite3').is_file())
            projection, = fixture.cache.glob('*.ndjson')
            self.assertEqual(original['classification_evidence'], {
                'projection_id': projection.stem,
                'trajectory_sha256': hashlib.sha256(projection.read_bytes()).hexdigest(),
                'raw_log_sha256': hashlib.sha256((fixture.directory / 'worker.ndjson').read_bytes()).hexdigest(),
            })
            previous_facts = {key: value for key, value in original.items()
                              if key not in ('classification_evidence', 'facts_sha256')}
            self.assertEqual(original['facts_sha256'], _digest({**previous_facts,
                'run_manifest_sha256': bound['run_manifest_sha256'],
                'final_status_sha256': bound['final_status_sha256']}))
            with patch.object(ObservedRecordingFacts, '_publish', side_effect=AssertionError('index rebuilt')):
                cold = ObservedRecordingFacts()
                self.assertEqual(original, read(cold))
                prediction = read(cold, start_us=200_000, end_us=300_000)
                self.assertEqual(prediction['summary']['observed_frames'], 1)
                self.assertEqual(prediction['summary']['motor_vehicle_tracks'], 0)
                self.assertEqual(prediction['summary']['track_totals_availability'], 'observed')
                self.assertEqual(prediction['tracks'], [])
                missing = read(cold, start_us=200_001, end_us=299_999)
                self.assertEqual(missing['summary']['observed_frames'], 0)
                self.assertEqual(missing['summary']['motor_vehicle_tracks'], 0)
                self.assertEqual(missing['summary']['track_totals_availability'], 'unavailable')
                tentative = read(cold, start_us=0, end_us=100_000)
                self.assertEqual(tentative['summary']['motor_vehicle_tracks'], 0)
                boundary = read(cold, start_us=100_000, end_us=100_001)
                self.assertEqual(boundary['summary']['motor_vehicle_tracks'], 1)
                self.assertEqual(boundary['intervals'][0]['motor_vehicle_track_starts'], 1)
                carry = read(cold, start_us=300_000, end_us=300_001)
                self.assertEqual(carry['summary']['motor_vehicle_tracks'], 1)
                self.assertEqual(carry['summary']['carry_in_tracks'], 1)
                self.assertEqual(carry['intervals'][0]['motor_vehicle_track_starts'], 0)
                legacy = recording_facts(self.sessions, bound, start_us=200_000, end_us=300_000)
                self.assertEqual(legacy['summary']['motor_vehicle_tracks'], 1)
                self.assertNotIn('observed_facts_sha256', legacy)
                self.assertNotIn('classification_evidence', legacy)

                with self.engine.begin() as db:
                    db.execute(self.review_table.insert(), {'track_id': track_id, 'review_revision': 1,
                               'status': 'assigned', 'study_class': 'LV', 'entry_origin': 'operator_entry'})
                revised = read(cold)
                self.assertEqual(original['observed_facts_sha256'], revised['observed_facts_sha256'])
                self.assertNotEqual(original['facts_sha256'], revised['facts_sha256'])
                self.assertEqual(revised['summary']['operator_assigned_tracks'], 1)

            target = root / 'export'
            manifest = write_recording_package(target, original, source_label='Fixture', run=bound)
            snapshot = original['observed_facts_sha256']
            self.assertEqual(manifest['provenance']['observed_facts_sha256'], snapshot)
            with (target / 'recording_summary.csv').open(encoding='utf-8-sig', newline='') as csv_file:
                summary = dict(list(csv.reader(csv_file))[1:])
                self.assertEqual(summary['Observed facts SHA-256'], snapshot)
                self.assertEqual(summary['Motor vehicle tracks'], '1')
                self.assertEqual(summary['Track totals availability'], 'observed')
            self.assertIn(snapshot.encode('ascii'), (target / 'report.pdf').read_bytes())
            book = load_workbook(target / 'study.xlsx', read_only=True)
            try:
                self.assertEqual(dict(book['Provenance'].values)['observed_facts_sha256'], snapshot)
            finally:
                book.close()

            gap_export = root / 'gap-export'
            write_recording_package(gap_export, missing, source_label='Fixture', run=bound)
            report = (gap_export / 'report.pdf').read_bytes()
            self.assertIn(b'Track totals are unavailable because this selection contains no analyzed frames.', report)
            self.assertNotIn(b'(0 of 1)', report)
            self.assertNotIn(b'Tracks by detector label', report)
            with (gap_export / 'recording_summary.csv').open(encoding='utf-8-sig', newline='') as csv_file:
                summary = dict(list(csv.reader(csv_file))[1:])
                self.assertEqual(summary['Track totals availability'], 'unavailable')
                self.assertEqual(summary['Motor vehicle tracks'], '0')
            book = load_workbook(gap_export / 'study.xlsx', read_only=True)
            try:
                summary = dict(book['Summary'].values)
                self.assertEqual(summary['Track totals availability'], 'unavailable')
                self.assertEqual(summary['Motor vehicle tracks'], 0)
            finally:
                book.close()

            index = root / 'observed-facts-v1' / 'index.sqlite3'
            with index.open('ab') as stream:
                stream.write(b'tampering')
            with self.assertRaisesRegex(RecordingReportError, 'observed_facts_unavailable'):
                read(ObservedRecordingFacts())

    @patch.object(rl_config, 'pageCompression', 0)
    def test_exports_same_facts_and_typed_measurement_tables(self):
        facts = recording_facts(self.sessions, self.run)
        event = {'kind': 'passage', 'line_or_route': 'Inbound line', 'direction': 'negative_to_positive',
                 'elapsed_us': 2_000_000, 'track_id': facts['tracks'][1]['track_id'], 'study_class': None,
                 'frame_before': 10, 'frame_after': 11}
        measurement = {'events': [event],
                       'coverage': [{'start_us': 0, 'end_us': 61_000_001, 'observed_us': 61_000_001,
                                     'status': 'partial'}],
                       'summaries': {'passages': [{'line_or_route': 'Inbound line',
                           'direction': 'negative_to_positive', 'count': 1, 'status': 'observed'},
                           {'line_or_route': 'Inbound line', 'direction': 'positive_to_negative',
                            'count': 0, 'status': 'observed'}],
                           'turns': [{'line_or_route': 'West & East', 'direction': 'through',
                                      'from_approach': 'west', 'to_approach': 'east', 'count': 0,
                                      'status': 'observed'}], 'speeds': []},
                       'source': {'kind': 'fixture'},
                       'config': {'turns': {'approaches': [{'key': 'west', 'start': [.25, .2], 'end': [.25, .4]},
                                                           {'key': 'east', 'start': [.75, .3], 'end': [.75, .6]}]}}}
        with TemporaryDirectory() as work:
            path = Path(work) / 'measured'
            refresh_source = {'job_id': str(uuid4()), 'manifest_sha256': 'f' * 64}
            manifest = write_recording_package(path, facts, source_label='=model "test"', run=self.run,
                                               measurement=measurement, refresh_source=refresh_source)
            self.assertEqual(manifest, json.loads((path / 'manifest.json').read_bytes()))
            self.assertEqual(manifest['provenance']['facts_sha256'], facts['facts_sha256'])
            self.assertEqual(manifest['provenance']['refresh_source'], refresh_source)
            for artifact in manifest['files']:
                raw = (path / artifact['name']).read_bytes()
                self.assertEqual(artifact['bytes'], len(raw))
                self.assertEqual(artifact['sha256'], hashlib.sha256(raw).hexdigest())

            pdf = (path / 'report.pdf').read_bytes()
            self.assertTrue(pdf.startswith(b'%PDF-'))
            for text in (b'Operator study class', b'Passages and turns by operator study class', b'(Unclassified)',
                         b'Line passages: Inbound line', b'Turning movements', b'Data quality and provenance'):
                self.assertIn(text, pdf)
            for name in (b'(LV)', b'(MV)', b'(HV)', b'(MC)'):
                self.assertGreaterEqual(pdf.count(name), 2)
            svg = ElementTree.parse(path / 'turning-diagram.svg').getroot()
            self.assertIn('West & East / Through / 0', ' '.join(svg.itertext()))
            self.assertFalse((path / 'speed_summary.csv').exists())
            with (path / 'tracks.csv').open(encoding='utf-8-sig', newline='') as handle:
                csv_tracks = list(csv.DictReader(handle))
            self.assertEqual((csv_tracks[1]['review_status'], csv_tracks[1]['study_class'], csv_tracks[1]['review_origin']),
                             ('unreviewed', '', ''))
            self.assertEqual((csv_tracks[3]['study_class'], csv_tracks[3]['review_revision']), ('MV', '1'))
            with (path / 'recording_summary.csv').open(encoding='utf-8-sig', newline='') as handle:
                csv_summary = {row['metric']: row['value'] for row in csv.DictReader(handle)}
            with (path / 'measurement_classes.csv').open(encoding='utf-8-sig', newline='') as handle:
                csv_classes = list(csv.reader(handle))
            self.assertEqual(csv_classes, [
                ['kind', 'line_or_route', 'direction', 'status', 'LV', 'MV', 'HV', 'MC', 'unclassified'],
                ['passage', 'Inbound line', 'negative_to_positive', 'observed', '0', '0', '0', '0', '1'],
                ['passage', 'Inbound line', 'positive_to_negative', 'observed', '0', '0', '0', '0', '0'],
                ['turn', 'West & East', 'through', 'observed', '0', '0', '0', '0', '0'],
            ])
            with (path / 'passage_intervals.csv').open(encoding='utf-8-sig', newline='') as handle:
                self.assertEqual([row['count'] for row in csv.DictReader(handle)], ['1', '0'])
            with (path / 'line_counts_by_minute.csv').open(encoding='utf-8-sig', newline='') as handle:
                minutes = list(csv.DictReader(handle))
            self.assertEqual({row['coverage'] for row in minutes}, {'observed'})
            self.assertEqual([(row['interval_start_us'], row['study_class']) for row in minutes
                              if row['direction'] == 'negative_to_positive' and row['count'] == '1'],
                             [('0', 'unclassified')])
            self.assertEqual(sum(int(row['count']) for row in minutes), 1)
            workbook = load_workbook(path / 'study.xlsx', read_only=True)
            try:
                self.assertEqual(workbook.sheetnames[:3], ['Summary', 'Counts', 'Line counts'])
                self.assertEqual(workbook.sheetnames[-2:], ['Notes', 'Provenance'])
                self.assertEqual(len(list(workbook['Counts by minute'].values)) - 1, len(minutes))
                rows = list(workbook['Tracks'].values)
                self.assertEqual([row[0] for row in rows[1:]], [row['track_id'] for row in csv_tracks])
                self.assertEqual(workbook['Summary']['B2'].data_type, 's')
                self.assertTrue(workbook['Summary']['B2'].value.startswith('PROTOTYPE_JSON:'))
                excel_summary = dict(workbook['Summary'].values)
                for name in ('LV', 'MV', 'HV', 'MC'):
                    key = f'Operator study class {name}'
                    self.assertEqual(int(csv_summary[key]), facts['summary']['study_classes'][name])
                    self.assertEqual(excel_summary[key], facts['summary']['study_classes'][name])
                self.assertEqual(csv_summary['Study class source'], excel_summary['Study class source'])
                class_rows = [list(map(str, row)) for row in workbook['Measurement classes'].values]
                self.assertEqual(class_rows, csv_classes)
                provenance = dict(workbook['Provenance'].values)
                self.assertIn(refresh_source['job_id'], provenance['refresh_source'])
                passage_rows = list(workbook['Passage intervals'].values)
                self.assertEqual([row[-1] for row in passage_rows[1:]], [1, 0])
            finally:
                workbook.close()

            clip = Path(work) / 'clip'
            clip_facts = recording_facts(self.sessions, self.run, end_us=60_500_000)
            self.assertEqual(clip_facts['summary']['operator_assigned_tracks'], 0)
            clip_manifest = write_recording_package(clip, clip_facts, source_label='Clip', run=self.run)
            self.assertNotIn('refresh_source', clip_manifest['provenance'])
            self.assertNotIn('results_sha256', clip_manifest['provenance'])
            self.assertNotIn('automatic_classification', clip_manifest['provenance'])
            self.assertEqual({row['name'] for row in clip_manifest['files']},
                             {'report.pdf', 'study.xlsx', 'recording_summary.csv', 'tracks.csv', 'track_starts.csv',
                              'notes.csv'})
            self.assertIn(b'Operator study class', (clip / 'report.pdf').read_bytes())
            self.assertIn(b'(MC)', (clip / 'report.pdf').read_bytes())
            with self.assertRaisesRegex(RecordingReportError, 'destination_exists'):
                write_recording_package(clip, facts, source_label='Clip', run=self.run)

    @patch.object(rl_config, 'pageCompression', 0)
    def test_exports_verified_pilot_classification_and_unavailable_selection(self):
        facts = recording_facts(self.sessions, self.run)
        observed_hash = 'd' * 64
        facts = {**facts, 'facts_mode': OBSERVED_FACTS_MODE, 'observed_facts_sha256': observed_hash,
                 'summary': {**facts['summary'], 'observed_frames': 100}}
        model = 'wkcn/TinyCLIP-ViT-8M-16-Text-3M-YFCC15M'
        counts = {'LV': 1, 'MV': 0, 'HV': 0, 'MC': 0, 'UNKNOWN': 2}
        exploratory = {
            'state': 'exploratory', 'model_id': model, 'counts': counts,
            'observed_facts_sha256': observed_hash,
        }

        with TemporaryDirectory() as work:
            for case, automatic, receipt, results_hash in (
                ('legacy', exploratory, 'c' * 64, 'a' * 64),
                ('adaptive', {**exploratory, 'policy_id': 'quality_and_temporal_vehicle_crops_v1'}, 'e' * 64, 'f' * 64),
                ('unavailable', {'state': 'unavailable'}, None, 'b' * 64),
            ):
                state = automatic['state']
                with self.subTest(case=case):
                    path = Path(work) / case
                    frozen = {**facts, 'results_sha256': results_hash, 'automatic_classification': automatic,
                              'automatic_classification_receipt_sha256': receipt}
                    manifest = write_recording_package(path, frozen, source_label='Example recording', run=self.run)
                    self.assertEqual(manifest, json.loads((path / 'manifest.json').read_bytes()))
                    self.assertFalse(manifest['field_accepted'])
                    self.assertEqual(manifest['provenance']['results_sha256'], results_hash)
                    self.assertEqual(manifest['provenance']['observed_facts_sha256'], observed_hash)
                    self.assertEqual(manifest['provenance']['automatic_classification'], automatic)
                    self.assertEqual(manifest['provenance']['automatic_classification_receipt_sha256'], receipt)

                    with (path / 'recording_summary.csv').open(encoding='utf-8-sig', newline='') as handle:
                        csv_summary = dict(list(csv.reader(handle))[1:])
                    with (path / 'study.xlsx').open('rb') as file:
                        book = load_workbook(file, read_only=True)
                        try:
                            xlsx_summary = dict(book['Summary'].values)
                            xlsx_provenance = dict(book['Provenance'].values)
                        finally:
                            book.close()
                    self.assertEqual(xlsx_provenance['results_sha256'], results_hash)
                    self.assertEqual(xlsx_provenance['automatic_classification_receipt_sha256'], receipt)
                    self.assertIn(state, xlsx_provenance['automatic_classification'])
                    for rows in (csv_summary, xlsx_summary):
                        self.assertEqual(rows['Results SHA-256'], results_hash)
                        self.assertEqual(rows['Observed facts SHA-256'], observed_hash)
                        self.assertEqual(rows['Automatic classification status'], state)
                        self.assertEqual(rows['Automatic classification field validation'], 'Pending')
                        self.assertEqual(int(rows['Operator study class MV']), 1)
                    pdf = (path / 'report.pdf').read_bytes()
                    self.assertTrue(pdf.startswith(b'%PDF-'))
                    self.assertIn(b'Automatic classification pilot', pdf)
                    self.assertIn(b'Field validation pending.', pdf)
                    self.assertIn(b'Operator study class', pdf)
                    pilot_page = next(stream for stream in pdf.split(b'endstream')
                                      if b'Automatic classification pilot' in stream)
                    self.assertIn(b'Field validation pending.', pilot_page)
                    # Hashes and model identity are bound on the provenance page, not inline with the counts.
                    provenance_page = next(stream for stream in pdf.split(b'endstream')
                                           if b'Data quality and provenance' in stream)
                    self.assertIn(b'(Results SHA-256)', provenance_page)
                    self.assertIn(results_hash.encode('ascii'), provenance_page)
                    if 'policy_id' in automatic:
                        self.assertIn(automatic['policy_id'].encode('ascii'), provenance_page)
                        self.assertIn(automatic['policy_id'], xlsx_provenance['automatic_classification'])
                        for rows in (csv_summary, xlsx_summary):
                            self.assertEqual(rows['Automatic classification policy'], automatic['policy_id'])
                    else:
                        self.assertNotIn(b'Pilot policy', provenance_page)
                        for rows in (csv_summary, xlsx_summary):
                            self.assertNotIn('Automatic classification policy', rows)
                    if state == 'exploratory':
                        self.assertIn(model.encode('ascii'), provenance_page)
                        self.assertIn(b'Automatic classification pilot, exploratory', pilot_page)
                        self.assertIn(b'(Model estimate, not validated)', pilot_page)
                        self.assertIn(b'(UNKNOWN)', pilot_page)
                        self.assertIn(b'(2)', pilot_page)
                        self.assertEqual(csv_summary['Automatic classification pilot model'], model)
                        self.assertEqual(xlsx_summary['Automatic classification pilot model'], model)
                        for name, count in counts.items():
                            self.assertEqual(csv_summary[f'Automatic pilot class {name}'], str(count))
                            self.assertEqual(xlsx_summary[f'Automatic pilot class {name}'], count)
                    else:
                        self.assertIn(b'No verified pilot classification is available', pilot_page)
                        self.assertNotIn(b'Model estimate, not validated', pdf)
                        self.assertNotIn('Automatic pilot class UNKNOWN', csv_summary)
                        self.assertNotIn('Automatic pilot class UNKNOWN', xlsx_summary)

    @patch.object(rl_config, 'pageCompression', 0)
    def test_capture_classes_add_client_list_estimates_and_four_class_summaries_keep_the_package(self):
        facts = recording_facts(self.sessions, self.run)
        observed_hash = 'd' * 64
        facts = {**facts, 'facts_mode': OBSERVED_FACTS_MODE, 'observed_facts_sha256': observed_hash,
                 'summary': {**facts['summary'], 'observed_frames': 100}, 'results_sha256': 'a' * 64,
                 'automatic_classification_receipt_sha256': 'c' * 64}
        taxonomy = load_capture_taxonomy()
        taxonomy_sha256 = hashlib.sha256(DEFAULT_CAPTURE_TAXONOMY.read_bytes()).hexdigest()
        four_class = {'state': 'exploratory', 'model_id': 'iisc-aim/UVH-26/UVH-26-MV-RT-DETRv2-S.pth',
                      'policy_id': 'uvh26_revised_matching_v1', 'observed_facts_sha256': observed_hash,
                      'counts': {'LV': 1, 'MV': 0, 'HV': 1, 'MC': 0, 'UNKNOWN': 1},
                      'processing': {'first_frames': 20, 'recovery_frames': 2, 'recovery_tracks': 1,
                                     'model_load_ms': 100, 'first_ms': 120, 'recovery_ms': 30}}
        capture_counts = {**dict.fromkeys((item['code'] for item in taxonomy['classes']), 0),
                          'PICKUP': 1, 'ARTICULATED_TRUCK': 1, NO_CAPTURE_CLASS: 1}
        zero_shot = {'state': 'exploratory', 'model_id': 'google/siglip2-base-patch16-256',
                     'policy_id': 'zero_shot_track_v2', 'observed_facts_sha256': observed_hash,
                     'counts': four_class['counts'], 'capture_counts': capture_counts}
        four_class_files = {'report.pdf', 'study.xlsx', 'recording_summary.csv', 'tracks.csv', 'track_starts.csv',
                            'notes.csv'}

        def package(path, automatic):
            manifest = write_recording_package(path, {**facts, 'automatic_classification': automatic},
                                               source_label='Example recording', run=self.run)
            with (path / 'recording_summary.csv').open(encoding='utf-8-sig', newline='') as handle:
                summary = dict(list(csv.reader(handle))[1:])
            with (path / 'notes.csv').open(encoding='utf-8-sig', newline='') as handle:
                notes = [row['note'] for row in csv.DictReader(handle)]
            book = load_workbook(path / 'study.xlsx', read_only=True)
            try:
                sheets = book.sheetnames
                counts_sheet = [row for row in book['Counts'].values if any(cell is not None for cell in row)]
            finally:
                book.close()
            return ({row['name'] for row in manifest['files']}, summary, notes, sheets, counts_sheet,
                    (path / 'report.pdf').read_bytes())

        with TemporaryDirectory() as work:
            files, summary, notes, sheets, counts_sheet, pdf = package(Path(work) / 'four-class', four_class)
            self.assertEqual(files, four_class_files)
            self.assertFalse([metric for metric in summary if 'reporting' in metric.lower()])
            self.assertFalse([note for note in notes if 'client' in note.lower()])
            self.assertEqual(sheets, ['Summary', 'Counts', 'Tracks', 'Track starts', 'Notes', 'Provenance'])
            self.assertEqual([row[0] for row in counts_sheet if isinstance(row[0], str)
                              and row[0].startswith('Model estimate (')], ['Model estimate (not validated)'])
            self.assertFalse([row for row in counts_sheet if 'client' in str(row[0]).lower()])
            self.assertNotIn(b'Awaiting client definition', pdf)
            self.assertNotIn(b'client list', pdf)
            self.assertNotIn(b'Reporting classes taxonomy', pdf)

            path = Path(work) / 'zero-shot'
            files, summary, notes, sheets, counts_sheet, pdf = package(path, zero_shot)
            self.assertEqual(files, four_class_files | {'automatic_reporting_classes.csv'})
            self.assertEqual(sheets, ['Summary', 'Counts', 'Tracks', 'Track starts', 'Automatic reporting classes',
                                      'Notes', 'Provenance'])
            self.assertEqual(summary['Automatic reporting classes taxonomy'], taxonomy['version'])
            self.assertEqual(summary['Automatic reporting classes taxonomy SHA-256'], taxonomy_sha256)
            self.assertEqual(summary['Automatic reporting class list itc-7-class-v1-draft'], 'unverified')
            self.assertEqual(summary['Automatic reporting class list itc-6-group-v1-draft'], 'unverified')
            self.assertEqual(summary['Automatic pilot class LV'], '1')
            client_notes = [note for note in notes if 'client' in note.lower()]
            self.assertEqual(len(client_notes), 1)
            for phrase in ('Model estimate', 'motor-vehicle tracks', 'draft', 'unverified',
                           'Never add these to operator-reviewed counts', taxonomy['version']):
                self.assertIn(phrase, client_notes[0])

            with (path / 'automatic_reporting_classes.csv').open(encoding='utf-8-sig', newline='') as handle:
                rows = list(csv.reader(handle))
            self.assertEqual(rows[0], ['scheme', 'column_kind', 'code', 'label', 'count', 'question_id'])
            motor_tracks = facts['summary']['motor_vehicle_tracks']
            for scheme in ('itc-7-class-v1-draft', 'itc-6-group-v1-draft'):
                columns = [row for row in rows[1:] if row[0] == scheme]
                definition = taxonomy['reporting_schemes'][scheme]
                self.assertEqual(sum(int(row[4]) for row in columns), motor_tracks)
                self.assertEqual([row[2] for row in columns if row[1] == 'code'], list(definition['codes']))
                self.assertIn([scheme, 'awaiting_definition', 'PICKUP', 'Pickup', '1', 'pickup_class'], columns)
                self.assertEqual(columns[-1], [scheme, 'no_capture_class', '', 'No capture class', '1', ''])
            self.assertEqual({row[0] for row in rows[1:]}, {'itc-7-class-v1-draft', 'itc-6-group-v1-draft'})
            self.assertIn(['itc-7-class-v1-draft', 'code', '7', 'Articulated, three or more axles', '1', ''], rows)
            self.assertIn(['itc-6-group-v1-draft', 'code', 'HGV', 'Heavy goods vehicles', '1', ''], rows)

            headings = [row[0] for row in counts_sheet if isinstance(row[0], str)
                        and row[0].startswith(('Model estimate (', 'Model estimate, unverified client list:'))]
            self.assertEqual(headings, [
                'Model estimate (not validated)',
                'Model estimate, unverified client list: Seven classes reported for automatic counts',
                'Model estimate, unverified client list: Six default groups unless otherwise agreed'])
            first_cells = [row[0] for row in counts_sheet]
            seven_class = counts_sheet[first_cells.index(headings[1]) + 1:first_cells.index(headings[2])]
            self.assertEqual(seven_class[0][:4], ('Code', 'Client class', 'Tracks', 'Share'))
            total = seven_class.index(next(row for row in seven_class if row[0] == 'Total'))
            self.assertEqual(seven_class[total][2:4], (motor_tracks, 1))
            self.assertEqual(sum(row[2] for row in seven_class[1:total]), motor_tracks)
            self.assertEqual([row[:3] for row in seven_class[1:total] if row[2]],
                             [('7', 'Articulated, three or more axles', 1), (None, 'Awaiting client definition: Pickup', 1),
                              (None, 'No capture class', 1)])
            sheet_notes = [row[0] for row in seven_class[total + 1:]]
            self.assertTrue(sheet_notes[0].startswith('Model estimate, not validated'))
            self.assertIn('Never add these to operator-reviewed counts', sheet_notes[0])
            self.assertIn('itc-7-class-v1-draft is a draft with status unverified', sheet_notes[1])
            self.assertEqual([note.split(':')[1].strip() for note in sheet_notes[2:6]],
                             ['Pickup. Open question pickup_class',
                              'Rigid truck, axle count not visible. Open question axles_not_visible',
                              'Other motor vehicle. Open question other_vehicles',
                              'Three-wheeler. Open question three_wheeler_class'])
            self.assertTrue(sheet_notes[6].startswith('No capture class:'))
            for phrase in (b'(Model estimate, unverified client list: Seven classes reported for automatic counts)',
                           b'(Model estimate, unverified client list: Six default groups unless otherwise agreed)',
                           b'(Awaiting client definition: Pickup)', b'(No capture class)',
                           b'(Model estimate, not validated: automatic classification pilot, exploratory.',
                           b'Open question pickup_class'):
                self.assertIn(phrase, pdf)
            provenance_page = next(stream for stream in pdf.split(b'endstream')
                                   if b'Data quality and provenance' in stream)
            self.assertIn(b'(Reporting classes taxonomy SHA-256)', provenance_page)
            self.assertIn(taxonomy_sha256.encode('ascii'), provenance_page)

            uncovered = {**zero_shot, 'counts': {**zero_shot['counts'], 'LV': 0},
                         'capture_counts': {**capture_counts, 'PICKUP': 0}}
            with self.assertRaisesRegex(RecordingReportError, 'reporting_classes_conflict'):
                write_recording_package(Path(work) / 'uncovered', {**facts, 'automatic_classification': uncovered},
                                        source_label='Example recording', run=self.run)

    def test_measurement_class_counts_preserve_partial_coverage_and_valid_speed_samples(self):
        facts = recording_facts(self.sessions, self.run)
        measured_track = facts['tracks'][3]
        event = {'kind': 'speed', 'line_or_route': 'Speed segment', 'direction': 'a_to_b',
                 'elapsed_us': 60_500_000, 'track_id': measured_track['track_id'],
                 'study_class': measured_track['study_class'], 'speed_kmh': 47.3}
        speed = {'line_or_route': 'Speed segment', 'direction': 'a_to_b', 'n': 1, 'mean_kmh': 47.3,
                 'p85_kmh': 47.3, 'status': 'exploratory'}
        measurement = {'events': [event], 'source': {'kind': 'fixture'}, 'config': {},
                       'coverage': [{'start_us': 0, 'end_us': 61_000_001, 'observed_us': 58_000_000,
                                     'status': 'incomplete'}],
                       'summaries': {'passages': [], 'turns': [], 'speeds': [speed,
                           {**speed, 'direction': 'b_to_a', 'n': 0, 'mean_kmh': None, 'p85_kmh': None,
                            'status': 'no_valid_traversals'}]}}
        with TemporaryDirectory() as work:
            path = Path(work) / 'measured'
            write_recording_package(path, facts, source_label='Speed sample', run=self.run, measurement=measurement)
            with (path / 'measurement_classes.csv').open(encoding='utf-8-sig', newline='') as handle:
                csv_classes = list(csv.reader(handle))
            self.assertEqual(csv_classes[1:], [
                ['speed', 'Speed segment', 'a_to_b', 'exploratory', '', '1', '', '', ''],
                ['speed', 'Speed segment', 'b_to_a', 'no_valid_traversals', '', '', '', '', ''],
            ])

    @patch.object(rl_config, 'pageCompression', 0)
    def test_incomplete_coverage_never_presents_lower_bounds_as_totals(self):
        facts = recording_facts(self.sessions, self.run)
        track = facts['tracks'][1]['track_id']
        events = [{'kind': 'passage', 'line_or_route': 'North', 'direction': 'Inbound', 'elapsed_us': 70_000_000,
                   'track_id': track, 'study_class': None, 'frame_before': 1, 'frame_after': 2},
                  {'kind': 'turn', 'line_or_route': 'West → East', 'direction': 'through', 'elapsed_us': 71_000_000,
                   'track_id': track, 'study_class': None, 'frame_before': 1, 'frame_after': 2}]
        approaches = [{'key': 'west', 'label': 'West', 'start': [.2, .2], 'end': [.2, .4]},
                      {'key': 'east', 'label': 'East', 'start': [.8, .2], 'end': [.8, .4]}]
        measurement = {'events': events, 'source': {'kind': 'fixture'}, 'config': {'turns': {'approaches': approaches}},
                       'coverage': [{'start_us': 0, 'end_us': 900_000_000, 'observed_us': 600_000_000,
                                     'status': 'incomplete'}],
                       'summaries': {'passages': [{'line_or_route': 'North', 'direction': 'Inbound', 'count': 1,
                                                   'status': 'partial_observation'},
                                                  {'line_or_route': 'North', 'direction': 'Outbound', 'count': None,
                                                   'status': 'partial_observation'}],
                                     'turns': [{'line_or_route': 'West → East', 'direction': 'through',
                                                'from_approach': 'west', 'to_approach': 'east', 'count': 1,
                                                'status': 'partial_observation'}], 'speeds': []}}
        with TemporaryDirectory() as work:
            path = Path(work) / 'incomplete'
            write_recording_package(path, facts, source_label='Partial', run=self.run, measurement=measurement)
            with (path / 'line_counts_by_minute.csv').open(encoding='utf-8-sig', newline='') as handle:
                minutes = list(csv.DictReader(handle))
            self.assertEqual({row['coverage'] for row in minutes}, {'incomplete'})
            # Observed events keep their count; unobserved zeros are blank, never 0.
            self.assertEqual(sorted({row['count'] for row in minutes}), ['', '1'])
            pdf = (path / 'report.pdf').read_bytes()
            lines_page = next(stream for stream in pdf.split(b'endstream') if b'Line passages: North' in stream)
            # Line and turning tables: no lower bound shown as a count, total or share.
            totals = lines_page[lines_page.index(b'Line passages: North'):lines_page.index(b'Passages and turns')]
            self.assertNotIn(b'(1)', totals)
            self.assertNotIn(b'100.0%', totals)
            self.assertIn(b'(West)', totals)
            self.assertIn(b'the events observed so far and the total is n/a', lines_page)
            workbook = load_workbook(path / 'study.xlsx', read_only=True)
            try:
                totals = [row[1:] for row in workbook['Line counts'].values if row and row[0] == 'Total']
            finally:
                workbook.close()
            self.assertEqual(len(totals), 2)
            for row in totals:
                self.assertTrue({value for value in row if value is not None} <= {'n/a'}, row)
                self.assertIn('n/a', row)
