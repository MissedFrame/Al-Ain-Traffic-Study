"""Live picture advisories, interval attribution and cross-format report checks."""
import csv
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from uuid import uuid4

from openpyxl import load_workbook

from test_live_uvh_export import fixture
from traffic_api.analysis import AnalysisSupervisor
from traffic_api.live_uvh_export import export
from traffic_api.live_uvh_preview import LivePreview
from traffic_api.picture_quality import PictureQuality


START = datetime(2026, 1, 1, 8, 14, 59, 800000, tzinfo=timezone.utc)


def frame(ms, signal='ok', epoch='a'):
    return dict(timestamp=(START+timedelta(milliseconds=ms)).isoformat(), picture_signal=signal,
                source_time={'epoch':epoch, 'relative_seconds': ms / 1000}, frame_id=ms+1, objects=[])


class QualityTests(TestCase):
    def setUp(self):
        self.quality = PictureQuality()

    def test_threshold_across_quarters_and_recovery(self):
        for ms in (0, 200, 399):
            self.quality.observe(frame(ms, 'blackout'))
        self.assertEqual(self.quality.snapshot()['impaired_ms'], 0)
        self.quality.observe(frame(400, 'blackout'))
        q = self.quality.snapshot()
        self.assertEqual(q['state'], 'blackout')
        self.assertEqual([r['impaired_ms'] for r in q['intervals']], [200, 200])
        self.quality.observe(frame(480))
        self.assertEqual(self.quality.snapshot()['state'], 'ok')
        self.assertEqual(self.quality.snapshot()['impaired_ms'], 400)

    def test_gap_intersects_both_intervals_and_restarts_timer(self):
        self.quality.observe(frame(0, 'whiteout'))
        self.quality.observe(frame(501, 'whiteout'))
        self.quality.observe(frame(900, 'whiteout'))
        q = self.quality.snapshot()
        self.assertEqual(q['impaired_ms'], 0)
        self.assertEqual([r['max_gap_ms'] for r in q['intervals']], [501,501])
        self.assertTrue(all(r['issues']==['gap'] for r in q['intervals']))

    def test_frozen_threshold_and_clock_resets(self):
        for ms in range(0, 2001, 500):
            self.quality.observe(frame(ms, 'frozen'))
        self.assertEqual(self.quality.snapshot()['state'], 'frozen')
        self.quality.observe(frame(2500, 'frozen', epoch='b'))
        self.quality.observe(frame(2450, 'frozen', epoch='b'))
        self.assertEqual(self.quality.snapshot()['state'], 'ok')
        self.assertEqual(self.quality.snapshot()['impaired_ms'], 2000)

    def test_no_picture_metadata_is_unknown_and_latency_is_bounded(self):
        self.quality.observe({'timestamp':START.isoformat()})
        self.assertEqual(self.quality.snapshot()['state'], 'unknown')
        self.quality.observe(frame(0))
        self.quality.observe(frame(1000*60*60*24*7))
        q = self.quality.snapshot()
        self.assertTrue(q['truncated'])
        self.assertEqual(len(q['intervals']), 96)
        self.assertEqual(q['intervals'][-1]['start_utc'], '2026-01-08T08:00:00+00:00')

    def test_preview_session_isolation_and_stale_drain(self):
        preview = LivePreview()
        preview.enabled = True
        preview.begin(str(uuid4()))
        for ms, admitted in ((0,True),(400,True),(800,False)):
            preview.frame(dict(frame(ms, 'blackout'),session_id=preview.session), admitted=admitted)
        self.assertEqual(preview.snapshot(True,totals_only=True)['picture_quality']['impaired_ms'], 400)
        preview.finish()
        self.assertEqual(preview.snapshot(False)['last_run']['picture_quality']['samples'], 2)
        preview.begin(str(uuid4()))
        self.assertEqual(preview.snapshot(False)['picture_quality']['samples'], 0)

    def test_unknown_picture_metadata_rejected_before_handling(self):
        for value in ('bogus', None, [], 0, True):
            self.assertIsNone(AnalysisSupervisor._validate_telemetry(None, {'picture_signal':value},1))
        self.assertEqual(AnalysisSupervisor._validate_telemetry(None, {'picture_signal':'ok'},1),
                         {'picture_signal':'ok'})

    def test_report_preserves_gap_without_event_and_flags_observed_interval(self):
        for ms in (0, 400, 1100):
            self.quality.observe(frame(ms, 'blackout'))
        snap = fixture()
        snap['context']['metrics']=dict(picture_quality=self.quality.snapshot(), max_gap_ms=700,
                                        gaps_over_500ms=1)
        with TemporaryDirectory() as tmp:
            target = Path(tmp)/'review'
            export(snap,target)
            with (target/'events.csv').open(encoding='utf-8-sig',newline='') as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(rows[0]['impaired_ms'],'400')
            self.assertEqual(rows[0]['max_gap_ms'],'700')
            self.assertEqual(rows[2]['picture_issues'],'blackout')
            self.assertEqual(rows[2]['impaired_ms'],'200')
            self.assertEqual(rows[-1]['scope'],'quality')
            self.assertEqual(rows[-1]['total'],'')
            self.assertEqual(rows[-1]['picture_issues'],'blackout, gap')
            book=load_workbook(target/'events.xlsx',read_only=True)
            try:
                headers,*values=book.active.values
                self.assertEqual(len(headers),20)
                self.assertEqual([[r[k] for k in headers] for r in rows],
                                 [['' if v is None else str(v) for v in r] for r in values])
            finally:
                book.close()
