"""Retention planning never changes any source, hold, backup or media file."""
from pathlib import Path
import hashlib
import json
import os
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from scripts import study_retention as r


def document(path, value):
    data = json.dumps(value).encode('utf-8')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return hashlib.sha256(data).hexdigest()


class RetentionTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        override = patch.object(r, 'ROOT', self.root)
        override.start()
        self.addCleanup(override.stop)
        self.studio = self.root / 'data/studio'
        self.sha = hashlib.sha256(b'video').hexdigest()
        self.master = self.studio / 'media/sha256' / (self.sha + '.mp4')
        self.master.parent.mkdir(parents=True)
        self.master.write_bytes(b'video')
        self.holds = self.root / 'data/retention-holds.json'
        self.generations = []
        for n in range(4):
            parent = self.root / 'output/local-backups' / ('study-2025010%dT030000Z-112233445566' % (n + 1))
            parent.mkdir(parents=True)
            (parent / 'snapshot.backup').write_bytes(r.MAGIC + b'P' + bytes(100))
            self.generations.append(parent.name)

    def run_fixture(self, *, compressed=False, **override):
        rid = str(uuid4())
        directory = self.studio / 'runs' / rid
        base = dict(session_id=str(uuid4()), input_sha256=self.sha, run_id=rid)
        manifest = document(directory / 'manifest.json', base)
        retained = document(directory / 'retention-manifest.json', dict(base, bytes=5))
        status = dict(base, state='completed', journal_pending=0, drain_state='drained',
                      error_code=None, processed_frames=10, accepted_frames=10, rejected_frames=0,
                      analysis_slot_state='released', run_manifest_sha256=manifest,
                      retention=dict(manifest_sha256=retained, sha256=self.sha))
        status.update(override)
        document(directory / 'status.json', status)
        document(directory / 'recording-completion.json', dict(run_id=rid, review='ready', classification='exploratory'))
        document(directory / 'close-receipt.json', dict(completed=True))
        document(directory / 'drain-receipt.json', dict(state='drained', last_observed_backlog=0))
        (directory / ('worker.ndjson.gz' if compressed else 'worker.ndjson')).write_bytes(b'trace')
        os.link(self.master, directory / 'retained-input.mp4')
        return directory

    def fingerprint(self):
        return {path: (path.stat().st_mtime_ns, path.read_bytes()) for path in self.root.rglob('*') if path.is_file()}

    def test_age_disk_media_links_and_immutable_preview(self):
        first, second = self.run_fixture(), self.run_fixture(compressed=True)
        before = self.fingerprint()
        self.assertFalse(r.plan()['logs']['archive_review'])
        result = r.plan(run_days=0, backup_days=0, min_free_gib=10**8)
        self.assertEqual(result['media']['logical_bytes'], 15)
        self.assertEqual(result['media']['distinct_file_bytes'], 5)
        self.assertEqual(result['media']['bytes_shared_by_hardlinks'], 10)
        self.assertEqual(result['bytes_authorized_for_deletion'], 0)
        self.assertTrue(result['disk']['warning'])
        self.assertEqual({row['run_id'] for row in result['logs']['archive_review']}, {first.name, second.name})
        self.assertEqual({g['generation'] for g in result['backups']['archive_review']}, set(self.generations[:2]))
        self.assertEqual(before, self.fingerprint())

    def test_active_failed_partially_drained_and_malformed_are_protected(self):
        for state in ('running', 'failed', 'stopped', 'interrupted'):
            self.run_fixture(state=state)
        self.run_fixture(drain_state='pending')
        self.run_fixture(journal_pending=2)
        self.run_fixture(analysis_slot_state='held')
        self.run_fixture(rejected_frames=1)
        bad = self.run_fixture()
        (bad / 'status.json').write_bytes(b'broken')
        (self.run_fixture() / 'worker.ndjson.gz').write_bytes(b'duplicate')
        (self.run_fixture() / 'manifest.json').write_bytes(b'{}')
        (self.run_fixture() / 'close-receipt.json').unlink()
        result = r.plan(run_days=0)
        self.assertFalse(result['logs']['archive_review'])
        self.assertEqual(sum(result['logs']['protected'].values()), 12)

    def test_holds_fail_closed(self):
        directory = self.run_fixture()
        document(self.holds, dict(version=1, runs=[directory.name], media_sha256=[], backups=[]))
        result = r.plan(run_days=0, backup_days=0)
        self.assertFalse(result['logs']['archive_review'])
        self.assertFalse(result['backups']['archive_review'])
        document(self.holds, dict(version=1, runs=[], media_sha256=[self.sha], backups=[]))
        self.assertFalse(r.plan(run_days=0)['logs']['archive_review'])
        document(self.holds, dict(version=1, runs=[], media_sha256=[], backups=[self.generations[0]]))
        self.assertEqual(len(r.plan(backup_days=0)['backups']['archive_review']), 1)
        document(self.holds, dict(version=1, runs=['bad'], media_sha256=[], backups=[]))
        with self.assertRaises(r.BackupError):
            r.plan()
        self.holds.write_text('{"runs":[],"runs":["protected"]}')
        with self.assertRaises(r.BackupError):
            r.plan()

    def test_study_and_report_references(self):
        directory = self.run_fixture()
        other = self.run_fixture()
        path = self.root / 'data/studies/a/study.json'
        document(path, {'run_id': directory.name})
        (self.studio / 'data/recording-reports' / other.name).mkdir(parents=True)
        result = r.plan(run_days=0)
        self.assertEqual(result['logs']['protected']['referenced'], 2)
        self.assertFalse(result['logs']['archive_review'])
        path.write_bytes(b'broken')
        self.assertEqual(r.plan(run_days=0)['logs']['protected']['unverified_study_references'], 2)

    def test_config_bounds_and_bad_generation(self):
        for params in (dict(run_days=-1), dict(keep_backups=0), dict(min_free_gib=float('nan')),
                       dict(backup_directory=self.studio)):
            with self.assertRaises(r.BackupError):
                r.plan(**params)
        (self.root / 'output/local-backups' / self.generations[-1] / 'snapshot.backup').write_bytes(b'bad')
        self.assertEqual(len(r.plan(backup_days=0)['backups']['archive_review']), 1)


if __name__ == '__main__':
    unittest.main()
