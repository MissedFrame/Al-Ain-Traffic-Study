"""Disk-backed snapshots preserve the legacy package, even with repeated events."""
import asyncio
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

import test_passage_batch as writer_fixture
from test_live_uvh_store import packet
from traffic_api import live_uvh_store as ledger
from traffic_api.live_uvh_export import export, freeze
from traffic_api.live_uvh_spool import export_spool
from traffic_api.main import _LiveReviewDownload


class SpoolTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.line = uuid4()

    def row(self, n):
        return ('passages', n, datetime(2026, 1, 1, tzinfo=timezone.utc), self.line,
                'positive_to_negative', UUID(int=n), 'car')

    def test_many_tracks_vote_pages_ambiguous_epochs_and_immutable_rows(self):
        sid, camera = str(uuid4()), str(uuid4())
        journal = self.folder / 'journal.sqlite'
        n = 4105
        with closing(sqlite3.connect(journal)) as db:
            db.executescript(ledger._SCHEMA)
            context = (sid, camera, '1' * 64, '2' * 64, 'policy')
            votes = [(f'{sid}:{k}', 'epoch', k, k, 1, 'LV', 'test', 1) for k in range(1,n+1)]
            ledger._append(db, context, votes + [(f'{sid}:1','new',n+1,n+1,1,'HV','test',1)])
        with export_spool(self.folder) as spool:
            spool.capture(self.row(k) for k in range(1,n+1))
            _, heads = ledger.read_votes(journal, camera, sid, spool, spool=spool)
            spool.seal()
            self.assertEqual(len(spool), n)
            self.assertEqual(next(iter(spool))['study_class'], 'UNAVAILABLE')
            self.assertEqual(sum(1 for _ in heads), n-1)
            self.assertEqual(heads.get(n)['study_class'], 'LV')
            self.assertEqual(next(iter(heads))['source_track_id'], 2)
            with self.assertRaises(sqlite3.OperationalError):
                spool.db.execute('DELETE FROM events')

    def test_duplicate_event_blocked(self):
        with export_spool(self.folder) as spool, self.assertRaisesRegex(ValueError, 'identity'):
            spool.capture([self.row(1), self.row(1)])

    def test_orphan_vote_blocked(self):
        with export_spool(self.folder) as spool, self.assertRaisesRegex(ValueError, 'outside selected'):
            spool.votes[1] = {'study_class': 'LV', 'source_track_id': 1}
            spool.seal()

    def test_low_disk_does_not_create_workspace(self):
        with patch('traffic_api.live_uvh_spool.shutil.disk_usage') as space:
            space.return_value.free = 0
            with self.assertRaises(OSError), export_spool(self.folder):
                self.fail('low disk was accepted')
        self.assertFalse(list(self.folder.iterdir()))

    def test_download_keeps_the_slot_until_a_disconnected_send_exits(self):
        cleanup, released = ExitStack(), []
        cleanup.callback(released.append, True)
        archive = self.folder / 'demo.zip'
        archive.write_bytes(b'test only')
        response = _LiveReviewDownload(archive, cleanup=cleanup)
        async def broken_send(message):
            self.assertFalse(released)
            raise OSError('disconnected')
        scope = {'type':'http', 'method':'GET', 'headers':[], 'asgi':{'spec_version':'2.4'}}
        with self.assertRaisesRegex(OSError, 'disconnected'):
            asyncio.run(response(scope, None, broken_send))
        self.assertEqual(released, [True])


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), 'requires an isolated PostgreSQL TEST_DATABASE_URL')
class SpoolProjectionTests(unittest.TestCase):
    setUp = writer_fixture.PassageBatchTests.setUp
    frame = writer_fixture.PassageBatchTests.frame
    enqueue = writer_fixture.PassageBatchTests.enqueue
    replay = writer_fixture.PassageBatchTests.replay

    def test_streamed_and_mutable_packages_match_and_detect_tampering(self):
        camera, sid = str(self.camera), str(self.sid)
        frames = [self.frame(n) for n in range(1, 9)]
        self.replay(frames + [dict(kind='end',session_id=sid,reason='stopped')])
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = ledger.LiveUVHStore(root / 'journal.sqlite', self.sessions)
            store.bind_camera(camera)
            store.open()
            try:
                store.begin(sid, '2' * 64, '1' * 64, 'uvh26_live_query_aware_v1', {})
                self.assertTrue(store.submit(packet(sid, 1, 'UNKNOWN')))
                store.finish(sid,rejected=0,state='stopped',error=None,revision=1,
                             metrics={'accepted_frames':8,'last_frame_id':8})
            finally:
                store.close()
            memory = freeze(store.path, self.sessions, camera, sid)
            with export_spool(root) as spool:
                frozen = freeze(store.path, self.sessions, camera, sid, spool=spool)
                frozen['as_of'] = memory['as_of']
                self.assertEqual(list(frozen['events']), memory['events'])
                self.assertEqual(list(frozen['votes']), memory['votes'])
                result = export(frozen, root / 'disk')
                self.assertEqual(result['event_count'], 3)
                self.assertEqual(result['review_queue_count'], 3)
                expected = json.dumps(memory,allow_nan=False,sort_keys=True,separators=(',',':')).encode()
                self.assertEqual(sha256(expected).hexdigest(), result['sha256']['snapshot.json'])
                other = export(memory, root / 'memory')
                for name in ('event_details.csv', 'events.csv', 'review_queue.csv'):
                    self.assertEqual(result['sha256'][name], other['sha256'][name])
            with closing(sqlite3.connect(store.path)) as db, db:
                db.execute("UPDATE live_uvh_revisions SET study_class='LV'")
            with TemporaryDirectory() as tmp2, export_spool(tmp2) as spool:
                with self.assertRaisesRegex(ValueError, 'integrity'):
                    freeze(store.path, self.sessions, camera, sid, spool=spool, allow_incomplete=True)
