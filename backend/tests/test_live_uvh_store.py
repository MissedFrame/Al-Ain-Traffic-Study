"""Only temporary journals and explicitly isolated PostgreSQL schemas."""
from contextlib import closing
from datetime import timedelta
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from traffic_api import live_uvh_store as ledger


def packet(sid, revision=1, label='PENDING', epoch='clock-a'):
    return dict(type='live_uvh', session_id=sid, state='running', metrics={},
                policy_id='uvh26_live_query_aware_v1', policy_sha256='1' * 64, model_sha256='2' * 64,
                updates=[dict(track_id=f'{sid}:1', revision=revision, study_class=label,
                              reason='fixture', frame_id=revision, epoch=epoch, supporting_views=3,
                              elapsed_us=revision * 100_000)])


def wait_for(check, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(.01)
    raise AssertionError('Expected state did not appear')


class JournalTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'journal.sqlite3'
        self.sid, self.camera = str(uuid4()), str(uuid4())
        self.store = ledger.LiveUVHStore(self.path, None, capacity=8)
        self.addCleanup(self.store.close)
        self.store.open()

    def test_durable_receipt_rejects_late_writes_and_flags_gaps(self):
        self.store.bind_camera(self.camera)
        for revisions, rejected, expected in (([1, 2], 0, True), ([], 0, True), ([2], 0, False), ([1], 1, False)):
            sid = str(uuid4())
            self.store.open()
            self.store.begin(sid, '2' * 64, '1' * 64, 'uvh26_live_query_aware_v1', {'input_size':640})
            for rev in revisions:
                self.assertTrue(self.store.submit(packet(sid, rev)))
            self.store.finish(sid, rejected=rejected, state='stopped', error=None,
                              revision=max(revisions, default=0), metrics={})
            self.store.close()
            context, _ = ledger.read_votes(self.path, self.camera, sid, [])
            self.assertEqual(context['complete'], expected, context)
            self.assertEqual(context['integrity'], 'verified')
            self.assertEqual(context['seal_version'], 1)
            self.assertRegex(context['history_sha256'], '^[0-9a-f]{64}$')
            self.assertEqual(context['journaled'], len(revisions))
            self.assertEqual(context['tracking']['input_size'], 640)
            self.store.open()
            self.store.submit(packet(sid, 3, 'HV'))
            self.store.close()
            saved, votes = ledger.read_votes(self.path, self.camera, sid, [(None, 1)])
            self.assertEqual(saved, context)
            self.assertNotEqual(votes.get(1, {}).get('study_class'), 'HV')

    def _sealed(self):
        self.store.bind_camera(self.camera)
        self.store.begin(self.sid, '2' * 64, '1' * 64, 'uvh26_live_query_aware_v1', {'input_size': 640})
        # Arrivals are intentionally out of revision order, with a distinct
        # uncounted track and an earlier superseded observation on track 1.
        for revision, track in ((3, 1), (1, 1), (2, 2)):
            item = packet(self.sid, revision, 'LV')
            item['updates'][0]['track_id'] = f'{self.sid}:{track}'
            self.assertTrue(self.store.submit(item))
        self.store.finish(self.sid, rejected=0, state='stopped', error=None, revision=3,
                          metrics={'picture_quality': {'coverage': [{'frames': 3}]}})
        self.store.close()
        facts, votes = ledger.read_votes(self.path, self.camera, self.sid, [(None, 1)])
        self.assertTrue(facts['complete'])
        self.assertEqual(facts['metrics']['picture_quality']['coverage'][0]['frames'], 3)
        self.assertEqual(votes[1]['revision'], 3)

    def test_seal_detects_changed_content_even_outside_current_vote_selection(self):
        self._sealed()
        other = str(uuid4())
        for index, sql in enumerate((
            'DELETE FROM live_uvh_revisions WHERE revision=3',
            'DELETE FROM live_uvh_revisions WHERE revision=2',
            'DELETE FROM live_uvh_revisions',
            "UPDATE live_uvh_revisions SET study_class='HV' WHERE revision=3",
            "UPDATE live_uvh_revisions SET reason='changed' WHERE revision=1",
            "UPDATE live_uvh_revisions SET journaled_at='other' WHERE revision=2",
            "UPDATE live_uvh_revisions SET source_track_id=4 WHERE revision=2",
            "UPDATE live_uvh_sessions SET policy_id='changed'",
            f"UPDATE live_uvh_sessions SET camera_id='{other}'",
            "UPDATE live_uvh_lifecycle SET tracking='{}'",
            "UPDATE live_uvh_lifecycle SET terminal='{'",
            "UPDATE live_uvh_lifecycle SET terminal=json_set(terminal,'$.journaled',1)",
            "UPDATE live_uvh_lifecycle SET terminal=json_set(terminal,'$.final_revision',1)",
            "UPDATE live_uvh_lifecycle SET terminal=json_remove(terminal,'$.history_sha256')",
            "UPDATE live_uvh_lifecycle SET terminal=json_set(terminal,'$.metrics.picture_quality.coverage[0].frames',9)",
        )):
            with self.subTest(change=sql):
                path = self.path.with_name(f'copy-{index}.sqlite3')
                with closing(sqlite3.connect(self.path)) as source, closing(sqlite3.connect(path)) as copy:
                    source.backup(copy)
                    with copy:
                        copy.execute(sql)
                camera = other if 'camera_id=' in sql else self.camera
                facts, votes = ledger.read_votes(path, camera, self.sid, [(None, 1)])
                self.assertFalse(facts['complete'])
                self.assertEqual(facts['integrity'], 'failed')
                self.assertEqual(votes, {})
                self.assertEqual(ledger.export_reason(facts, 3, [3]), 'journal_integrity_failed')

    def test_legacy_terminal_never_silently_upgraded(self):
        self._sealed()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE live_uvh_lifecycle SET terminal=json_remove(terminal,'$.history_sha256','$.seal_version')")
        facts, votes = ledger.read_votes(self.path, self.camera, self.sid, [(None, 1)])
        self.assertFalse(facts['complete'])
        self.assertEqual(facts['integrity'], 'legacy')
        self.assertEqual(votes[1]['revision'], 3)
        self.assertEqual(ledger.export_reason(facts, 3, [3]), 'journal_unsealed')

    def test_new_run_cannot_adopt_a_legacy_journal_with_the_same_id(self):
        self.store.bind_camera(self.camera)
        self.assertTrue(self.store.submit(packet(self.sid, 1, 'LV')))
        self.store.close()
        self.store.open()
        self.store.begin(self.sid, '2' * 64, '1' * 64, 'uvh26_live_query_aware_v1', {})
        self.store.finish(self.sid, rejected=0, state='stopped', error=None, revision=1, metrics={})
        self.store.close()
        facts, votes = ledger.read_votes(self.path, self.camera, self.sid, [(None, 1)])
        self.assertEqual(facts['error'], 'missing_session_receipt')
        self.assertFalse(facts['complete'])
        self.assertEqual(votes[1]['study_class'], 'LV')

    def test_finish_cannot_seal_a_different_camera(self):
        self.store.bind_camera(self.camera)
        self.store.begin(self.sid, '2' * 64, '1' * 64, 'uvh26_live_query_aware_v1', {})
        self.store.bind_camera(str(uuid4()))
        self.store.finish(self.sid, rejected=0, state='stopped', error=None, revision=0, metrics={})
        self.store.close()
        facts, _ = ledger.read_votes(self.path, self.camera, self.sid, [])
        self.assertEqual(facts['error'], 'session_not_finalized')
        self.assertEqual(self.store.snapshot()['storage']['dropped'], 1)

    def test_interrupted_session_stays_incomplete_after_restart(self):
        self.store.bind_camera(self.camera)
        self.store.begin(self.sid, '2' * 64, '1' * 64, 'uvh26_live_query_aware_v1', {})
        self.store.submit(packet(self.sid))
        self.store.close()
        self.store.open()
        context, _ = ledger.read_votes(self.path, self.camera, self.sid, [])
        self.assertFalse(context['complete'])
        self.assertEqual(context['error'], 'session_not_finalized')

    def test_session_pinning_retry_conflict_and_restart(self):
        self.assertFalse(self.store.submit(packet(self.sid)))
        self.store.bind_camera(self.camera)
        good = packet(self.sid)
        self.assertTrue(self.store.submit(good))
        good['updates'][0]['study_class'] = 'MV'  # Producer no longer owns queued scalars.
        self.assertTrue(self.store.submit(packet(self.sid)))
        self.assertTrue(self.store.submit(good))
        self.assertTrue(self.store.submit(packet(self.sid, 2, 'LV') | dict(policy_sha256='3' * 64)))
        self.assertTrue(self.store.submit(packet(self.sid, 2, 'LV')))
        self.store.close()
        status = self.store.snapshot()['storage']
        self.assertEqual(status, dict(journaled=2, conflicts=2, pending=0, dropped=1, error=None))
        self.assertFalse(self.store.submit(packet(self.sid)))
        self.store.open()
        self.store.bind_camera(str(uuid4()))
        self.assertTrue(self.store.submit(packet(self.sid, 3, 'MC')))
        self.store.bind_camera(self.camera)
        self.assertTrue(self.store.submit(packet(self.sid, 2, 'LV')))
        self.store.close()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT study_class FROM live_uvh_revisions ORDER BY revision').fetchall(),
                             [('PENDING',), ('LV',)])
            self.assertEqual(db.execute('SELECT camera_id FROM live_uvh_sessions').fetchall(), [(self.camera,)])
        self.assertEqual(self.store.snapshot()['storage']['conflicts'], 3)

    def test_reject_invalid_evidence_without_killing_writer(self):
        self.store.bind_camera(self.camera)
        for change in [dict(track_id=f'{uuid4()}:1'), dict(epoch=''), dict(study_class='car'),
                       dict(revision=True), dict(frame_id=-1)]:
            invalid = packet(self.sid)
            invalid['updates'][0].update(change)
            self.assertTrue(self.store.submit(invalid))
        self.assertTrue(self.store.submit(packet(self.sid)))
        self.store.close()
        self.assertEqual(self.store.snapshot()['storage'],
                         dict(dropped=5, conflicts=0, journaled=1, pending=0, error=None))

    def test_bounded_backpressure_does_not_wait_for_io(self):
        self.store.bind_camera(self.camera)
        started, release = threading.Event(), threading.Event()
        append = ledger._append

        def slow_append(*args):
            started.set()
            release.wait(3)
            return append(*args)

        with patch.object(ledger, '_append', slow_append):
            try:
                self.assertTrue(self.store.submit(packet(self.sid)))
                self.assertTrue(started.wait(2))
                for n in range(2, 10):
                    self.assertTrue(self.store.submit(packet(self.sid, n)))
                self.assertFalse(self.store.submit(packet(self.sid, 10)))
                self.assertEqual(self.store.snapshot()['storage']['pending'], 9)
            finally:
                release.set()
                self.store.close()
        self.assertEqual(self.store.snapshot()['storage']['journaled'], 9)

    def test_database_failure_isolated_from_journal_and_session(self):
        self.store.bind_camera(self.camera)
        self.assertTrue(self.store.submit(packet(self.sid)))
        wait_for(lambda: self.store.snapshot()['storage']['journaled'])
        with patch.object(ledger, 'project_events', side_effect=OSError('database unavailable')):
            wait_for(lambda: self.store.snapshot(self.sid)['storage']['error'] == 'event_counts_unavailable')
            self.assertTrue(self.store.submit(packet(self.sid, 2, 'LV')))
            wait_for(lambda: self.store.snapshot(self.sid)['storage']['journaled'] == 2)
        with patch.object(ledger, 'project_events', return_value=dict(session_id=self.sid, intervals=[])):
            self.assertEqual(wait_for(lambda: self.store.snapshot(self.sid)['counts']), dict(session_id=self.sid))
            self.assertIsNone(self.store.snapshot(str(uuid4()))['counts'])
            self.assertIsNone(self.store.snapshot(None)['counts'])

    def test_journal_failure_visible_and_recoverable(self):
        self.store.bind_camera(self.camera)
        self.path.mkdir()
        self.store.submit(packet(self.sid))
        wait_for(lambda: self.store.snapshot()['storage']['error'] == 'journal_unavailable')
        self.path.rmdir()
        self.store.submit(packet(self.sid, 2, 'LV'))
        self.store.close()
        self.assertEqual(self.store.snapshot()['storage'],
                         dict(journaled=1, dropped=1, conflicts=0, pending=0, error=None))


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), 'requires explicitly isolated PostgreSQL')
class PostgresProjectionTests(unittest.TestCase):
    def test_late_class_retains_intervals_and_cannot_duplicate_crossings(self):
        from traffic_api.live_uvh_export import freeze, export
        from postgres_test_helper import isolated_postgres_schema
        from test_passage_engine import config as line_config
        from test_turning_engine import config as turning_config, NORTH_SOUTH, box, T0
        from traffic_api.models import Camera, Site, ModelVersion, CountingLine, TurningConfiguration, VehicleClass
        from traffic_api.persistence import TrackWriter, LABEL_CODES
        from traffic_api import passage_engine, turning_engine, passage_store, turning_store

        with TemporaryDirectory() as tmp, isolated_postgres_schema() as (_, _, sessions):
            journal = Path(tmp) / 'journal.sqlite3'
            with sessions() as db:
                site = Site(name='Synthetic projection fixture', timezone_name='Asia/Dubai')
                model = ModelVersion(version='fixture', weights_ref='fixture', license_id='fixture', settings={})
                db.add_all([site, model])
                db.flush()
                camera = Camera(site_id=site.id, name='Test', media_path='test')
                db.add(camera)
                db.flush()
                line, turn = line_config(), turning_config()
                db.add(CountingLine(camera_id=camera.id, name='Test', version=1, enabled=True,
                                    config=line, config_sha256=passage_engine.config_sha256(line)))
                db.add(TurningConfiguration(camera_id=camera.id, name='Test', version=1, enabled=True,
                                            config=turn, config_sha256=turning_engine.config_sha256(turn)))
                db.add_all([VehicleClass(code=code, label=code) for code in LABEL_CODES.values()])
                db.commit()
                camera_id, sid = str(camera.id), str(uuid4())
                counting = passage_store.capture_context(db, camera.id)
                turning = turning_store.capture_context(db, camera.id)
            writer = TrackWriter('isolated', Path(tmp) / 'events.sqlite', session_factory=sessions)
            writer.open()
            try:
                writer.prepare_capture(camera.id, model.id, counting_context=counting, turning_context=turning)
                # The turn begins before 07:15 UTC and completes after that boundary.
                origin = T0 + timedelta(minutes=14, seconds=59, milliseconds=700)
                for n, point in enumerate(NORTH_SOUTH, 1):
                    obj = dict(track_id=f'{sid}:1', label='car', confidence=.9, box=box(*point),
                               confirmed=n >= 3, track_hits=n, first_frame_id=1, first_seen_at=origin.isoformat())
                    self.assertTrue(writer.submit_frame(
                        camera.id, sid, n, origin + timedelta(seconds=.1 * (n - 1)), [obj],
                        tracking=dict(algorithm='motion_v2', min_hits=3, max_lost_seconds=1.5, ended_ids=[])))
                wait_for(lambda: not writer.snapshot()['pending'])
                with self.assertRaisesRegex(ValueError, 'closed analysis session'):
                    freeze(journal, sessions, camera_id, sid)
                self.assertTrue(writer.end_session(sid, 'stopped'))
                wait_for(lambda: not writer.snapshot()['pending'])
            finally:
                writer.close(timeout=5)
            store = ledger.LiveUVHStore(journal, sessions)
            store.open()
            store.bind_camera(camera_id)
            try:
                self.assertTrue(store.submit(packet(sid)))
                wait_for(lambda: store.snapshot()['storage']['journaled'] == 1)
                result = ledger.project_events(journal, sessions, camera_id, sid)
                for kind in ('passages', 'turns'):
                    self.assertEqual(result[kind]['PENDING'], 1)
                self.assertTrue(store.submit(packet(sid, 5, 'LV')))
                self.assertTrue(store.submit(packet(sid, 4, 'HV')))
                self.assertTrue(store.submit(packet(sid, 5, 'LV')))
                wait_for(lambda: store.snapshot()['storage']['pending'] == 0)
                snapshot = wait_for(lambda: store.snapshot(sid)['counts'])
                for kind in ('passages', 'turns'):
                    self.assertEqual(snapshot[kind]['total'], 1)
                    self.assertEqual(snapshot[kind]['LV'], 1)
            finally:
                store.close()
            result = ledger.project_events(journal, sessions, camera_id, sid)
            self.assertEqual([(x['kind'], x['start_utc'], x['LV']) for x in result['intervals']],
                             [('turns', T0.isoformat(), 1), ('passages', (T0 + timedelta(minutes=15)).isoformat(), 1)])
            self.assertEqual(ledger.project_events(journal, sessions, str(uuid4()), sid)['turns']['total'], 0)
            self.assertEqual(ledger.project_events(journal, sessions, camera_id, str(uuid4()))['passages']['total'], 0)
            with self.assertRaisesRegex(ValueError, 'No matching journaled'):
                freeze(Path(tmp) / 'not-a-journal', sessions, camera_id, sid)
            with self.assertRaisesRegex(ValueError, 'unsealed'):
                freeze(journal, sessions, camera_id, sid)
            snapshot = freeze(journal, sessions, camera_id, sid, allow_incomplete=True)
            self.assertFalse(snapshot['complete'])
            self.assertEqual(snapshot['votes'][0]['revision'], 5)
            for kind in ('passages', 'turns'):
                self.assertEqual(sum(row['frames'] for row in snapshot['coverage'] if row['kind'] == kind), 8)
            self.assertEqual(snapshot['context']['model_sha256'], '2' * 64)
            store.open()
            store.bind_camera(camera_id)
            self.assertTrue(store.submit(packet(sid, 6, 'MC', 'clock-b')))
            store.close()
            result = ledger.project_events(journal, sessions, camera_id, sid)
            self.assertEqual(result['turns']['UNAVAILABLE'], 1)
            self.assertEqual(result['passages']['UNAVAILABLE'], 1)
            # New evidence cannot change a previously frozen selection.
            report = Path(tmp) / 'report'
            export(snapshot, report)
            saved = json.loads((report / 'snapshot.json').read_bytes())
            self.assertEqual(saved['turns']['LV'], 1)
            self.assertEqual(saved['passages']['LV'], 1)
            self._dashboard_eligibility(sessions, camera_id, sid, Path(tmp))
            if os.environ.get('ALAIN_TEST_LIVE_SCALE') == '1':
                self._scale_projection(sessions, camera_id, sid, Path(tmp))

    def _dashboard_eligibility(self, sessions, camera_id, sid, folder):
        from traffic_api.live_uvh_export import freeze
        path = folder / 'eligibility.sqlite'
        store = ledger.LiveUVHStore(path, sessions)
        store.bind_camera(camera_id)
        store.open()
        try:
            # An unrelated failure must not poison a healthy session.
            self.assertTrue(store.submit(packet(str(uuid4()), -1)))
            store.begin(sid, '2' * 64, '1' * 64, 'uvh26_live_query_aware_v1', {})
            self.assertTrue(store.submit(packet(sid, 1, 'HV')))
            store.finish(sid, rejected=0, state='stopped', error=None, revision=1,
                         metrics=dict(accepted_frames=8, last_frame_id=8))
            wait_for(lambda: store.snapshot()['storage']['pending'] == 0)
            self.assertEqual(store.snapshot()['storage']['dropped'], 1)
            self.assertFalse(store.snapshot(sid)['export_eligible'])
            wait_for(lambda: store.snapshot(sid)['export_eligible'])
            self.assertIsNone(store.snapshot(sid)['export_reason'])
            self.assertTrue(freeze(path, sessions, camera_id, sid)['complete'])
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("UPDATE live_uvh_revisions SET study_class='MC'")
            wait_for(lambda: store.snapshot(sid)['export_reason'] == 'journal_integrity_failed')
            status = store.snapshot(sid)
            self.assertFalse(status['export_eligible'])
            self.assertEqual(status['counts']['turns']['UNAVAILABLE'], 1)
            with self.assertRaisesRegex(ValueError, 'integrity check failed'):
                freeze(path, sessions, camera_id, sid, allow_incomplete=True)
            self.assertEqual(store.snapshot(str(uuid4()))['export_reason'], 'verification_pending')
        finally:
            store.close()

    def _scale_projection(self, sessions, camera_id, sid, folder):
        """Expand the isolated crossing fixture, including late same-frame inserts."""
        from sqlalchemy import text
        from traffic_api.live_uvh_export import freeze, export
        dbfile = folder / 'scale.sqlite'
        store = ledger.LiveUVHStore(dbfile, sessions)
        store.bind_camera(camera_id)
        store.open()
        self.addCleanup(store.close)
        store.begin(sid, '2' * 64, '1' * 64, 'uvh26_live_query_aware_v1', {})
        store.submit(packet(sid, 1, 'LV'))
        wait_for(lambda: store.snapshot()['storage']['pending'] == 0)
        totals = ledger.LiveTotals(camera_id, sid)
        # Every event has a unique key. Many events on a single track stress
        # both multiplicity accounting and one late vote moving 100,000 events.
        for target in (24999, 25000, 25001, 100000):
            with sessions.begin() as db:
                for table, index, n in [('passage_events','crossing_index',target-target//2),
                                        ('turning_events','occurrence_index',target//2)]:
                    db.execute(text(f"""
                        INSERT INTO {table}
                        SELECT (jsonb_populate_record(NULL::{table},
                            to_jsonb(t) || jsonb_build_object('id',gen_random_uuid(),'{index}',k))).*
                        FROM {table} t CROSS JOIN generate_series(
                            (SELECT max({index})+1 FROM {table}), :n) k
                        WHERE t.{index}=1
                    """), {'n':n})
            result = totals.refresh(dbfile, sessions, set())
            for kind, expected in [('passages',target-target//2), ('turns',target//2)]:
                self.assertEqual(result['measurement_status'][kind], 'observed')
                self.assertEqual(result[kind]['total'], expected)
                self.assertEqual(result[kind]['LV'], expected)
            # Simulate the reader failing. A fresh reader rebuilds from disk.
            if target == 25001:
                with self.assertRaises(OSError):
                    totals.refresh(dbfile, unittest.mock.Mock(side_effect=OSError), set())
                totals = ledger.LiveTotals(camera_id, sid)
                self.assertEqual(totals.refresh(dbfile, sessions, set())['passages'], result['passages'])
        self.assertTrue(store.submit(packet(sid, 2, 'HV')))
        store.finish(sid, rejected=0, state='stopped', error=None, revision=2, metrics={})
        store.close()
        result = totals.refresh(dbfile, sessions, {1})
        for kind in ('passages','turns'):
            self.assertEqual(result[kind]['LV'], 0)
            self.assertEqual(result[kind]['HV'], 50000)
        frozen = freeze(dbfile, sessions, camera_id, sid)
        manifest = export(frozen, folder / 'large-report')
        self.assertEqual(manifest['event_count'], 100000)
        self.assertEqual(manifest['review_queue_count'], 0)
        self.assertTrue(manifest['complete'])
