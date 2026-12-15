"""Replay edge cases with synthetic records only. No server, camera or database."""
from __future__ import annotations

import base64
from collections import Counter
import csv
from datetime import datetime, timedelta, timezone
import gzip
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import UUID

from openpyxl import load_workbook

from test_live_uvh_export import fixture
from test_recording_measurements import Fixture, RUN
from traffic_api import recording_evidence
from traffic_api.live_uvh_export import export
from traffic_api.live_uvh_store import summarize_events
from traffic_api.recording_measurements import _elapsed_coverage
from traffic_api.recording_report import _minute_counts, RecordingReportError
from traffic_api.study_recorder import preflight


def read_csv(path):
    with path.open(encoding='utf-8-sig', newline='') as source:
        return list(csv.DictReader(source))


class TemporaryCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()


class EventReportTests(TemporaryCase):
    def setUp(self):
        super().setUp()
        self.dest = self.root / 'package'
        self.snapshot = fixture()

    def reject(self):
        with self.assertRaises(ValueError):
            export(self.snapshot, self.dest)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_midnight_utc_microsecond_boundary_and_repeated_track(self):
        midnight = datetime(2026, 1, 1, 4, tzinfo=timezone(timedelta(hours=4)))
        east, west = UUID(int=1), UUID(int=2)
        events = [
            ('passages', 91, midnight - timedelta(microseconds=1), west, 'in', UUID(int=3)),
            ('passages', 91, midnight, west, 'out', UUID(int=4)),
            ('passages', 91, midnight, east, 'in', UUID(int=5)),
            ('turns', 91, midnight, east, 'east>west:through', UUID(int=6)),
        ]
        labels = {91: dict(study_class='MV')}
        counts = summarize_events('camera', 'session', events, labels)
        self.assertEqual(counts['passages']['MV'], 3)
        self.assertEqual(counts['turns']['MV'], 1)
        self.assertEqual(Counter(row['start_utc'] for row in counts['intervals']),
                         {'2025-12-31T23:45:00+00:00': 1, '2026-01-01T00:00:00+00:00': 3})
        self.assertTrue(all(row['total'] == row['MV'] == 1 for row in counts['intervals']))

    def test_partial_geometry_does_not_report_session_zero(self):
        self.snapshot['geometry_ids']['passages'].append(str(UUID(int=19)))
        self.snapshot['availability']['passages'] = 'partial'
        manifest = export(self.snapshot, self.dest)
        self.assertEqual(manifest['availability']['passages'], 'partial')
        rows = read_csv(self.dest / 'events.csv')
        self.assertEqual((rows[0]['total'], rows[0]['LV']), ('', ''))
        self.assertEqual(next(r for r in rows if r['kind'] == 'passages' and r['scope'] == 'interval')['total'], '2')
        self.assertEqual(len(read_csv(self.dest / 'event_details.csv')), 3)

    def test_incomplete_review_preserves_all_three_open_outcomes(self):
        s = self.snapshot
        s['votes'][0]['study_class'] = s['events'][0]['study_class'] = 'PENDING'
        for counts in (s['passages'], s['intervals'][0]):
            counts.update(LV=0, PENDING=1)
        s['complete'] = False
        result = export(s, self.dest)
        queue = read_csv(self.dest / 'review_queue.csv')
        self.assertEqual(result['review_queue_count'], 3)
        self.assertEqual([r['study_class'] for r in queue], ['PENDING', 'UNAVAILABLE', 'UNKNOWN'])
        self.assertTrue(all(r['journal_status'] == 'INCOMPLETE' for r in queue))
        self.assertEqual(queue, read_csv(self.dest / 'event_details.csv'))

    def test_formula_like_camera_and_geometry_labels_are_plain_text(self):
        geometry = self.snapshot['events'][0]['geometry_id']
        self.snapshot.update(camera_name=' =1+1', site_name='+123',
                             geometry_labels={geometry: dict(name='@gate', directions={'positive_to_negative': '-exit'})})
        export(self.snapshot, self.dest)
        first = read_csv(self.dest / 'event_details.csv')[0]
        for key in ('camera_name', 'site_name', 'geometry_name', 'direction_name'):
            self.assertTrue(first[key].startswith("'"))
        book = load_workbook(self.dest / 'events.xlsx', read_only=True, data_only=False)
        self.addCleanup(book.close)
        self.assertFalse(any(cell.data_type == 'f' for sheet in book for row in sheet for cell in row))

    def test_duplicate_event_id_does_not_increment_grand_total(self):
        self.snapshot['events'][1]['event_id'] = self.snapshot['events'][0]['event_id']
        self.reject()

    def test_naive_event_time_has_no_implicit_local_offset(self):
        self.snapshot['events'][1]['observed_at'] = '2026-01-01T08:14:59.999999'
        self.reject()

    def test_coverage_geometry_outside_selected_lines(self):
        self.snapshot['coverage'][0]['geometry_id'] = str(UUID(int=29))
        self.reject()

    def test_journal_label_disagrees_with_frozen_details(self):
        self.snapshot['votes'][0]['study_class'] = 'HV'
        self.reject()

    def test_totals_match_but_event_is_in_another_quarter(self):
        self.snapshot['events'][0]['observed_at'] = '2026-01-01T08:15:00Z'
        self.reject()


class CoverageTests(unittest.TestCase):
    def test_moving_observed_time_across_quarters_rejected_even_if_total_matches(self):
        spans = [(899000000, 900000000)]
        coverage = _elapsed_coverage(spans, 899000000, 901000000)
        minutes = _elapsed_coverage(spans, 899000000, 901000000, width_us=60000000)
        minutes[0].update(observed_us=0, status='incomplete')
        minutes[1].update(observed_us=1000000, status='partial')
        with self.assertRaises(RecordingReportError):
            _minute_counts(dict(coverage=coverage, minute_coverage=minutes, events=[],
                                summaries=dict(passages=[], turns=[])))

    def test_only_a_single_microsecond_observed_across_a_minute(self):
        ranges = [(59_999_999, 60_000_000)]
        bins = _elapsed_coverage(ranges, 59_999_999, 60_000_001, width_us=60_000_000)
        self.assertEqual([(r['observed_us'], r['status']) for r in bins], [(1, 'partial'), (0, 'incomplete')])

    def test_multiple_gaps_conserve_clipped_observed_time(self):
        ranges = [(0, 2_000), (8_000, 60_000_001), (120_000_000, 900_000_000), (901_000_000, 902_000_000)]
        first, last = 1_000, 901_000_005
        expected = 1_000 + 59_992_001 + 780_000_000 + 5
        for width in (900_000_000, 60_000_000):
            rows = _elapsed_coverage(ranges, first, last, width_us=width)
            self.assertEqual(sum(r['observed_us'] for r in rows), expected)
            self.assertEqual(sum(r['end_us']-r['start_us'] for r in rows), last-first)
            self.assertTrue(all(a['end_us'] == b['start_us'] for a, b in zip(rows, rows[1:])))

    def test_half_open_span_never_accepts_an_event_at_exclusive_end(self):
        coverage = _elapsed_coverage([(0, 60_000_000)], 0, 60_000_000)
        with self.assertRaises(RecordingReportError):
            _minute_counts(dict(coverage=coverage, summaries={},
                                events=[dict(kind='turn', elapsed_us=60_000_000)]))

    def test_no_frame_coverage_cannot_manufacture_zero(self):
        coverage = _elapsed_coverage([], 0, 60_000_000)
        rows = _minute_counts(dict(coverage=coverage, events=[], summaries=dict(
            passages=[dict(line_or_route='West', direction='in')], turns=[])))
        self.assertEqual(len(rows), 5)
        self.assertTrue(all(r[-2:] == (None, 'incomplete') for r in rows))


class RecordingEvidenceTests(TemporaryCase):
    def setUp(self):
        super().setUp()
        run = self.root / 'data/studio/runs' / RUN
        run.parent.mkdir(parents=True)
        self.imported = Fixture(self.root, [.2, .3, .7, .8])
        self.imported.directory.rename(run)
        self.imported.directory = run
        self.cache = self.imported.cache = self.root / 'data/studio/data/recording-reports' / RUN / 'trajectory-cache'
        for number, frame in enumerate(self.imported.rows[1:], 1):
            frame['image_jpeg_base64'] = base64.b64encode(b'\xff\xd8' + bytes([number]) + b'\xff\xd9').decode()
        self.parent = self.root / 'output/vision/review-evidence'
        self.run = run

    def seal(self):
        self.imported.write_log()
        self.imported.measure()

    def reject(self):
        with self.assertRaises(ValueError):
            recording_evidence.extract(self.root, RUN, frames=[1, 4], archive=True)
        self.assertFalse(list(self.parent.glob('*')))

    def test_archive_only_preserves_worker_crlf_and_frame_bytes(self):
        self.seal()
        raw = (self.run/'worker.ndjson').read_bytes()
        target = recording_evidence.extract(self.root, RUN, archive=True)
        self.assertEqual(gzip.decompress((target/'worker.ndjson.gz').read_bytes()), raw)
        receipt = json.loads((target/'manifest.json').read_bytes())
        self.assertEqual(receipt['archive']['restored_sha256'], sha256(raw).hexdigest())
        self.assertEqual(receipt['extracted_frames'], [])
        self.assertFalse(list(target.glob('*.jpg')))

    def test_invalid_base64_after_valid_frame_leaves_no_partial_files(self):
        self.imported.rows[4]['image_jpeg_base64'] = 'not valid base64!'
        self.seal()
        self.reject()

    def test_valid_base64_without_jpeg_end_marker(self):
        self.imported.rows[4]['image_jpeg_base64'] = base64.b64encode(b'\xff\xd8truncated').decode()
        self.seal()
        self.reject()

    def test_trajectory_tamper_same_byte_length(self):
        self.seal()
        compact = next(self.cache.glob('*.ndjson'))
        raw = compact.read_bytes()
        compact.write_bytes(b'X' + raw[1:])
        self.reject()

    def test_corrupt_log_digest_fails_after_scanning_all_frames(self):
        self.seal()
        receipt = next(self.cache.glob('*.json'))
        document = json.loads(receipt.read_bytes())
        document['source']['raw_log_sha256'] = '0' * 64
        receipt.write_text(json.dumps(document), encoding='utf-8')
        self.reject()

    def test_terminal_receipt_changed_after_extraction_is_rejected(self):
        self.seal()
        original = recording_evidence._extract
        def change_receipt(*args):
            result = original(*args)
            (self.run/'close-receipt.json').write_text('{}', encoding='utf-8')
            return result
        with patch.object(recording_evidence, '_extract', side_effect=change_receipt):
            self.reject()

    def test_missing_projection_and_bound_selector_do_not_build_a_cache(self):
        with self.assertRaises(ValueError):
            recording_evidence.extract(self.root, RUN, frames=list(range(1, 102)))
        with self.assertRaises((ValueError, FileNotFoundError)):
            recording_evidence.extract(self.root, RUN, frames=[1])
        self.assertFalse(self.cache.exists())
        self.assertFalse(self.parent.exists())


class RecorderBudgetTests(TemporaryCase):
    def test_fractional_duration_and_last_short_segment_round_up(self):
        with patch('traffic_api.study_recorder.shutil.disk_usage') as usage:
            usage.return_value.free = 1_000_000
            result = preflight(self.root, bitrate_mbps=.5, min_free_bytes=0, margin_percent=0,
                               segment_seconds=2, max_seconds=2.000001)
        self.assertEqual(result['estimated_bytes'], 125_001)
        self.assertEqual(result['estimated_segment_bytes'], 125_000)
        self.assertEqual(result['estimated_segments'], 2)
        self.assertFalse(list(self.root.iterdir()))

    def test_explicit_72h_limit_exceeds_default_guard_even_on_large_disk(self):
        with patch('traffic_api.study_recorder.shutil.disk_usage') as usage:
            usage.return_value.free = 10**12
            result = preflight(self.root, bitrate_mbps=4, min_free_bytes=10*1024**3)
        self.assertEqual(result['estimated_bytes'], 155_520_000_000)
        self.assertEqual(result['estimated_segments'], 864)
        self.assertEqual(result['blockers'], ['recorder_total_byte_limit'])

    def test_invalid_or_conflicting_budget_sources_never_probe(self):
        with patch('traffic_api.study_recorder.subprocess.run') as run:
            for change in ({'sample': 'sample.mp4'}, {'max_seconds': 259201}, {'min_free_bytes': True},
                           {'segment_seconds': 0}, {'segment_seconds': 1}, {'margin_percent': -1},
                           {'margin_percent': float('nan')}, {'max_bytes': False}, {'bitrate_mbps': None}):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    preflight(self.root, **(dict(min_free_bytes=0, bitrate_mbps=8) | change))
            run.assert_not_called()

    def test_missing_unparseable_or_zero_video_duration_rejected(self):
        (self.root/'clip.mp4').write_bytes(b'fixture')
        with patch('traffic_api.study_recorder.shutil.which', return_value='ffprobe'), \
                patch('traffic_api.study_recorder.subprocess.run') as run:
            for output in ('not JSON', '{"streams":[]}', '{"streams":[{}]}', '{"streams":[null]}',
                           '{"streams":[{"duration":true}]}', '{"streams":[42]}',
                           '{"streams":[{"duration":"0"}]}', '{"streams":[{"duration":"NaN"}]}'):
                run.return_value.stdout = output
                with self.subTest(output=output), self.assertRaises(ValueError):
                    preflight(self.root, sample='clip.mp4', min_free_bytes=1)
