"""Portable checks for the closed-session provisional export renderers."""
import csv
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch
from uuid import uuid4

from openpyxl import load_workbook

from traffic_api.live_uvh_export import export, freeze
from traffic_api.models import AnalysisSession, Camera, CountingLine, ModelVersion, PassageSession, Site, TurningSession
from traffic_api.live_uvh_store import summarize_events


def fixture():
    geometry = uuid4()
    at = datetime(2026, 1, 1, 8, 14, 59, tzinfo=timezone.utc)
    events = [('passages', 1, at, geometry, 'positive_to_negative', uuid4()),
              ('passages', 2, at, geometry, 'positive_to_negative', uuid4()),
              ('turns', 3, at, geometry, 'west>south:left', uuid4())]
    votes = {1: {'study_class': 'LV'}, 3: {'study_class': 'UNKNOWN'}}
    snapshot = summarize_events(str(uuid4()), str(uuid4()), events, votes)
    snapshot.update(provisional=True, field_accepted=False, complete=True,
                    context=dict(policy_id='test', tracking={'source': 'stub'}, integrity='verified', complete=True,
                                 session_id=snapshot['session_id'], camera_id=snapshot['camera_id']),
                    geometry_ids={kind: [str(geometry)] for kind in ('passages', 'turns')},
                    availability=dict.fromkeys(('passages', 'turns'), 'observed'),
                    votes=[dict(session_id=snapshot['session_id'], source_track_id=n, revision=n, **vote)
                           for n, vote in votes.items()],
                    events=[dict(kind=kind, study_class=votes.get(n, {}).get('study_class', 'UNAVAILABLE'),
                                 observed_at=stamp.isoformat(), source_track_id=n,
                                 geometry_id=str(geometry), direction=direction, event_id=str(eid))
                            for kind, n, stamp, _, direction, eid in events],
                    coverage=[dict(start_utc='2026-01-01T08:00:00+00:00', kind=kind,
                                   geometry_id=str(geometry), frames=10) for kind in ('passages','turns')])
    return snapshot


class LiveUVHExportTests(unittest.TestCase):
    def test_empty_road_watermark_and_independent_line_counts(self):
        sid, camera, site, model = [uuid4() for _ in range(4)]
        at = datetime(2026, 1, 1, 8, tzinfo=timezone.utc)
        ids = [uuid4(), uuid4()]
        lines = [dict(id=str(i), config=dict(positive_label='In', negative_label='Out')) for i in ids]
        records = {
            AnalysisSession: AnalysisSession(camera_id=camera, model_version_id=model, last_frame_id=13,
                                             started_at=at, ended_at=at),
            Camera: Camera(name='Test', site_id=site), Site: Site(id=site, name='Site', timezone_name='UTC'),
            ModelVersion: ModelVersion(), PassageSession: PassageSession(context={'lines': lines}),
            TurningSession: None, CountingLine: CountingLine(name='Test line')}
        sessions = MagicMock()
        sessions.return_value.__enter__.return_value.get.side_effect = lambda table, key: records[table]
        context = dict(camera_id=str(camera), session_id=str(sid), complete=True, integrity='verified',
                       metrics=dict(last_frame_id=13, accepted_frames=10))
        coverage = [dict(start_utc=at.isoformat(), kind='passages', geometry_id=str(i), frames=10) for i in ids]
        with patch('traffic_api.live_uvh_export._coverage', return_value=coverage), \
                patch('traffic_api.live_uvh_export.read_votes', return_value=(context, {})), \
                patch('traffic_api.live_uvh_export.read_events', return_value=[]):
            snapshot = freeze(None, sessions, str(camera), str(sid))
            self.assertTrue(snapshot['complete'])
            self.assertEqual(snapshot['availability'], dict(passages='observed', turns='unconfigured'))
            coverage[1]['frames'] = 9
            with self.assertRaisesRegex(ValueError, 'coverage mismatch'):
                freeze(None, sessions, str(camera), str(sid))
            coverage[1]['frames'] = 10
            context['metrics']['last_frame_id'] = 12
            self.assertTrue(freeze(None, sessions, str(camera), str(sid), allow_incomplete=True)['frame_mismatch'])
            context.update(integrity='failed', complete=False)
            with self.assertRaisesRegex(ValueError, 'integrity check failed'):
                freeze(None, sessions, str(camera), str(sid), allow_incomplete=True)
            context.update(integrity='legacy')
            with self.assertRaisesRegex(ValueError, 'unsealed'):
                freeze(None, sessions, str(camera), str(sid))
            self.assertFalse(freeze(None, sessions, str(camera), str(sid), allow_incomplete=True)['complete'])

    def test_refuse_malformed_coverage_and_conflicting_vote_heads(self):
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / 'review'
            cases = [
                ('coverage', dict(kind='duplicate')), ('coverage', {}),
                ('coverage', dict(start_utc='2026-01-01T08:00:00Z')),
                ('coverage', dict(start_utc='2026-01-01T08:10:55')),
                ('coverage', dict(start_utc='2026-01-01T08:00:00')),
                ('coverage', dict(start_utc='2026-01-01T08:12:00Z')),
                ('coverage', dict(start_utc='2026-01-01T08:00:00.000001Z')),
                *(('coverage', dict(start_utc='2026-01-01T08:15:00Z', frames=n)) for n in (-1, 0, True, 0.5)),
                ('votes', dict(study_class='MC')), ('votes', {}),
                ('votes', dict(source_track_id=4)), ('votes', dict(source_track_id=True)),
            ]
            for field, changes in cases:
                with self.subTest(field=field, change=changes):
                    snapshot = fixture()
                    snapshot[field].insert(0, {**snapshot[field][0], **changes})
                    with self.assertRaises(ValueError):
                        export(snapshot, target)
                    self.assertFalse(target.exists())

    def test_refuse_votes_or_receipts_from_other_sessions(self):
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / 'review'
            for scope in ('context', 'votes'):
                for key in ('session_id', 'camera_id'):
                    with self.subTest(scope=scope, key=key):
                        snapshot = fixture()
                        item = snapshot['context'] if scope == 'context' else snapshot['votes'][0]
                        item[key] = str(uuid4())
                        with self.assertRaises(ValueError):
                            export(snapshot, target)
                        self.assertFalse(target.exists())

    def test_consistent_spreadsheet_and_csv_with_hashes(self):
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / 'review'
            snapshot = fixture()
            snapshot.update(camera_name='Camera 1', site_name='Test street', geometry_labels={
                snapshot['events'][0]['geometry_id']: dict(name='West gate',
                    directions={'positive_to_negative': 'Departing'})})
            snapshot['events'][0].update(observed_label='car', class_at_confirmation='PENDING')
            result = export(snapshot, target)
            self.assertEqual(result, json.loads((target / 'manifest.json').read_bytes()))
            self.assertFalse(result['field_accepted'])
            self.assertEqual(set(result['sha256']), {'snapshot.json', 'events.csv', 'events.xlsx', 'events.pdf',
                                                     'event_details.csv', 'review_queue.csv'})
            with (target / 'event_details.csv').open(encoding='utf-8-sig', newline='') as handle:
                details = list(csv.DictReader(handle))
            with (target / 'review_queue.csv').open(encoding='utf-8-sig', newline='') as handle:
                review = list(csv.DictReader(handle))
            self.assertEqual([row['event_id'] for row in details], [e['event_id'] for e in snapshot['events']])
            self.assertEqual(details[0]['camera_name'], 'Camera 1')
            self.assertEqual(details[0]['site_name'], 'Test street')
            self.assertEqual(details[0]['direction_name'], 'Departing')
            self.assertEqual(details[0]['geometry_name'], 'West gate')
            self.assertEqual(details[0]['observed_label'], 'car')
            self.assertEqual(details[0]['class_at_confirmation'], 'PENDING')
            self.assertEqual(details[1]['class_at_confirmation'], '')
            self.assertEqual(review, details[1:])
            self.assertEqual(result['review_queue_count'], 2)
            self.assertEqual(review[0]['reason'], 'no_unambiguous_revision')
            for name, digest in result['sha256'].items():
                self.assertEqual(sha256((target / name).read_bytes()).hexdigest(), digest)
            self.assertEqual(json.loads((target / 'snapshot.json').read_bytes()), snapshot)
            self.assertTrue((target / 'events.pdf').read_bytes().startswith(b'%PDF'))
            with (target / 'events.csv').open(encoding='utf-8-sig', newline='') as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual([(x['scope'], x['total']) for x in rows], [
                ('session', '2'), ('session', '1'), ('interval', '2'), ('interval', '1'),
                ('coverage', ''), ('coverage', '')])
            self.assertEqual(rows[0]['UNAVAILABLE'], '1')
            self.assertEqual(rows[1]['UNKNOWN'], '1')
            self.assertEqual(rows[4]['frames'], '10')
            self.assertEqual(rows[2]['start_utc'], '2026-01-01T08:00:00+00:00')
            book = load_workbook(target / 'events.xlsx', read_only=True)
            try:
                headers, *workbook_rows = list(book['Provisional counts'].values)
                self.assertEqual(len(workbook_rows), len(rows))
                for row, workbook_row in zip(rows, workbook_rows, strict=True):
                    self.assertEqual(row['snapshot_sha256'], result['sha256']['snapshot.json'])
                    for name, value in zip(headers, workbook_row, strict=True):
                        self.assertEqual(row[name], '' if value is None else str(value))
                self.assertEqual(book['Snapshot']['B2'].value, result['sha256']['snapshot.json'])
            finally:
                book.close()
            with self.assertRaises(FileExistsError):
                export(snapshot, target)

    def test_replay_review_flags_include_classified_pairs_without_deleting_events(self):
        snapshot = fixture()
        sid = snapshot['session_id']
        snapshot.update(test_only=True, clip_seconds=90,
                        replay=dict(nearby_pairs=[[sid+':1', sid+':2', 17.1]],
                                    opposite_direction_ids=[sid+':3']))
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / 'report'
            manifest = export(snapshot, target)
            self.assertEqual(manifest['event_count'], 3)
            self.assertEqual(manifest['review_queue_count'], 3)
            with (target/'review_queue.csv').open(encoding='utf-8-sig', newline='') as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(rows[0]['study_class'], 'LV')
            self.assertEqual(rows[0]['review_flags'], 'nearby_crossing')
            self.assertEqual(rows[1]['review_flags'], 'unresolved_class|nearby_crossing')
            self.assertEqual(rows[2]['review_flags'], 'unresolved_class|opposite_directions')

    def test_no_partial_package_on_failure(self):
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / 'review'
            with patch('traffic_api.live_uvh_export._pdf', side_effect=OSError):
                with self.assertRaises(OSError):
                    export(fixture(), target)
            self.assertFalse(target.exists())
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_refuse_inconsistent_totals_or_buckets(self):
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / 'review'
            for broken in ('totals', 'intervals', 'events', 'direction', 'geometry_id', 'start_utc'):
                snapshot = fixture()
                if broken == 'totals':
                    snapshot['passages']['total'] += 1
                elif broken == 'events':
                    snapshot['events'][1]['study_class'] = 'LV'
                elif broken == 'intervals':
                    snapshot['intervals'][0]['UNKNOWN'] += 1
                else:
                    snapshot['intervals'][0][broken] = 'changed'
                with self.assertRaisesRegex(ValueError, 'Unreconciled'):
                    export(snapshot, target)
                self.assertFalse(target.exists())

    def test_missing_geometry_and_coverage_are_not_zeros(self):
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / 'partial'
            snapshot = fixture()
            snapshot.update(summarize_events(snapshot['camera_id'], snapshot['session_id'], [], {}))
            snapshot.update(complete=False, coverage=[], votes=[], events=[])
            snapshot['geometry_ids']['turns'] = []
            snapshot['availability'] = dict(passages='no_coverage', turns='unconfigured')
            manifest = export(snapshot, target)
            self.assertFalse(manifest['complete'])
            with (target / 'events.csv').open(encoding='utf-8-sig', newline='') as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual([(r['total'], r['status'], r['journal_status']) for r in rows],
                             [('', 'no_coverage', 'INCOMPLETE'), ('', 'unconfigured', 'INCOMPLETE')])
