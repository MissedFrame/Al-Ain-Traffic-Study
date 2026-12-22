"""Scale safeguards exercised without production connections or media."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch

from traffic_api.live_uvh_store import LiveUVHStore
from traffic_api.persistence import TrackWriter
from traffic_api.recording_storage import read_worker, retain_video, worker_path, write_worker
from traffic_api.registry import _persistence_snapshot


class CapacityTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.writer = TrackWriter('test', self.root/'journal.db', session_factory=MagicMock())

    def test_queue_budget_warning_and_disk_pressure(self):
        w = self.writer
        with patch('traffic_api.persistence.time.monotonic', return_value=100), \
                patch('traffic_api.persistence.shutil.disk_usage', return_value=Mock(free=1024)):
            w._usage_samples.append((90, 0, 0))
            w._pending_outbox = 100
            w._pending_outbox_bytes = 32 * 1024**2
            status = _persistence_snapshot(w.snapshot)
            self.assertEqual(status['outbox_seconds_remaining'], 69)
            self.assertTrue(status['outbox_warning'])
            self.assertTrue(status['disk_warning'])
            w._pending_outbox_bytes = 0
            w._pending_outbox = 0
            self.assertIsNone(w.snapshot()['outbox_seconds_remaining'])
            w._pending_outbox = 249936
            self.assertEqual(w.snapshot()['outbox_seconds_remaining'], 0)
            w._pending_outbox = 1
            w._usage_samples.clear()
            self.assertIsNone(w.snapshot()['outbox_seconds_remaining'])

    def test_failed_sampling_cannot_reject_a_successful_commit(self):
        w = self.writer
        session = w._session_factory.return_value.__enter__.return_value = Mock()
        with sqlite3.connect(':memory:') as journal, \
                patch.object(w, '_apply'), \
                patch('traffic_api.assessments.resolve_pending'), \
                patch('traffic_api.turning_store.flush_states'), \
                patch('traffic_api.passage_store.replay_batch'), \
                patch('traffic_api.assessments.database_health', side_effect=ValueError('private')) as health:
            journal.execute('create table track_outbox(id integer primary key, payload text, created_at text)')
            for n in range(2):
                w._store_outbox(journal, dict(kind='frame', _ingress_sequence=n + 1))
                self.assertEqual(w._replay(journal)['remaining'], 0)
            self.assertEqual(session.commit.call_count, 2)
            self.assertEqual(health.call_count, 1)
            self.assertEqual(journal.execute('select count(*) from track_outbox').fetchone()[0], 0)
            state = w.snapshot()
            self.assertTrue(state['assessments']['health_sample_failed'])
            self.assertEqual(state['committed_since_start'], 2)
            self.assertNotIn('private', json.dumps(state))

    def test_terminal_receipt_has_reserved_space_after_data(self):
        store = LiveUVHStore(self.root/'classes.db', None, capacity=1)
        store._camera = 'camera'
        store._threads = [Mock()]
        store._queue.put_nowait(('rows', None, None))
        self.assertFalse(store.submit({'session_id':'s', 'updates':[{}]}))
        store.finish('s', rejected=0, state='stopped', error=None, revision=1, metrics={})
        self.assertEqual([store._queue.get_nowait()[0] for _ in range(2)], ['rows', 'finish'])

    def test_evidence_round_trip_crc_and_conflicting_versions(self):
        original = '{"type":"frame","frame_id":1}\n' * 700
        for compressed in (False, True):
            d = self.root/str(compressed)
            d.mkdir()
            with write_worker(d, compress=compressed, native_newlines=False) as trace:
                trace.write(original)
            path = worker_path(d)
            with read_worker(path) as trace:
                self.assertEqual(trace.read(), original.encode())
            with self.assertRaises(FileExistsError), write_worker(d, compress=not compressed, native_newlines=False):
                self.fail()
            if compressed:
                path.write_bytes(path.read_bytes()[:-4])
                with self.assertRaises(ValueError), read_worker(path) as trace:
                    trace.read()
                (d/'worker.ndjson').touch()
                with self.assertRaises(ValueError):
                    worker_path(d)

    def test_run_content_sharing_does_not_alias_import_or_overwrite_evidence(self):
        src = self.root/'original.mp4'
        src.write_bytes(b'recording' * 1000)
        digest = hashlib.sha256(src.read_bytes()).hexdigest()
        kept = []
        for n in range(2):
            run = self.root/str(n)
            run.mkdir()
            mode = retain_video(self.root,src,run,digest,src.stat().st_size)
            target = run/'retained-input.mp4'
            kept.append(target)
            self.addCleanup(target.chmod, stat.S_IWRITE | stat.S_IREAD)
            self.assertFalse(os.path.samefile(src,target))
            self.assertEqual(src.read_bytes(),target.read_bytes())
            with self.assertRaises(FileExistsError):
                retain_video(self.root,src,run,digest,src.stat().st_size)
        if os.name == 'nt' and mode == 'sha256-link-v1':
            self.assertTrue(os.path.samefile(*kept))
        before = kept[0].read_bytes()
        src.write_bytes(b'changed')
        self.assertEqual(kept[0].read_bytes(), before)

    def test_wrong_digest_is_never_accepted(self):
        src = self.root/'original.mp4'
        src.write_bytes(b'video')
        dest = self.root/'new'
        dest.mkdir()
        with self.assertRaises(ValueError):
            retain_video(self.root,src,dest,'0'*64,5)
        self.assertFalse((self.root/'media'/'sha256'/('0'*64+'.mp4')).exists())
