"""Exercise only temporary installations and restore targets."""
from contextlib import closing, redirect_stderr, redirect_stdout
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from scripts import study_backup as b


class BackupTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name).resolve()
        self.root = self.base / 'checkout'
        self.output = self.root / 'output'
        self.target = self.output / 'restored'
        self.key = self.base / 'private.key'
        self.output.mkdir(parents=True)
        patched = patch.object(b, 'ROOT', self.root)
        patched.start()
        self.addCleanup(patched.stop)
        for name in ('.toolchain', 'data/studio/postgres', 'data/postgres', 'models', 'config'):
            (self.root / name).mkdir(parents=True)
        (self.root / '.env').write_bytes(b'DB_PASS=PRIVATE')
        (self.root / 'data/studio/database.json').write_bytes(b'{"password":"PRIVATE"}')
        (self.root / '.toolchain/runtime.json').write_bytes(b'{}')
        (self.root / '.toolchain/test.exe').write_bytes(b'not included')
        self.controls = dict(zip(b.CLUSTERS, ('1234', '5678')))
        for key in self.controls:
            db = self.root / key
            (db / 'PG_VERSION').write_bytes(b'18\n')
            (db / 'global').mkdir()
            (db / 'global/pg_control').write_bytes(b'control')
        self.journal = self.root / 'data/history.sqlite3'
        with closing(sqlite3.connect(self.journal)) as db:
            db.executescript("""
                CREATE TABLE track_outbox(id INTEGER PRIMARY KEY,payload TEXT);
                INSERT INTO track_outbox VALUES(1,'event');
                CREATE TABLE live_uvh_lifecycle(terminal TEXT);
                INSERT INTO live_uvh_lifecycle VALUES(NULL);
            """)
        self.secret = b'MEDIA-CONTENT' + os.urandom(b.BLOCK)
        sha = hashlib.sha256(self.secret).hexdigest()
        self.media = Path('data/studio/media/sha256') / (sha + '.mp4')
        self.retained = Path('data/studio/runs') / str(uuid4()) / 'retained-input.mp4'
        for path in (self.root / self.media, self.root / self.retained):
            path.parent.mkdir(parents=True)
        (self.root / self.media).write_bytes(self.secret)
        os.link(self.root / self.media, self.root / self.retained)

    def command(self, *args, error=False):
        out, err = StringIO(), StringIO()
        with patch.object(b.sys, 'argv', ['study_backup.py', *map(str, args)]), redirect_stdout(out), redirect_stderr(err):
            code = b.main()
        self.assertEqual(code, int(error), err.getvalue())
        self.assertNotIn('DB_PASS', err.getvalue() + out.getvalue())
        self.assertNotIn('PRIVATE', err.getvalue() + out.getvalue())
        return json.loads((err if error else out).getvalue())

    def roundtrip(self, encrypted):
        key = ['--key-file', self.key] if encrypted else []
        if encrypted:
            self.command('keygen', *key)
            self.command('keygen', *key, error=True)
        before = b.inventory(self.root)
        made = self.command('create', '--destination', self.output, *(key or ['--local-only']))
        self.assertEqual(made['media_links'], 1)
        snapshot = Path(made['snapshot'])
        checked = self.command('verify', '--snapshot', snapshot, *key)
        self.assertEqual(made['digest'], checked['digest'])
        restored = self.command('restore', '--snapshot', snapshot, '--target', self.target, *key)
        self.assertEqual(restored['digest'], checked['digest'])
        self.assertEqual(restored['pending_outbox'], 1)
        self.assertEqual(restored['unsealed_uvh'], 1)
        self.assertEqual(restored['sqlite_checked'], 1)
        self.assertEqual((self.target / '.env').read_bytes(), (self.root / '.env').read_bytes())
        self.assertTrue((self.target / self.media).samefile(self.target / self.retained))
        self.assertFalse((self.target / self.media).samefile(self.root / self.media))
        self.assertEqual((self.target / self.retained).read_bytes(), self.secret)
        self.assertTrue((self.target / 'config').is_dir())
        self.assertFalse((self.target / '.toolchain/test.exe').exists())
        self.assertEqual(before, b.inventory(self.root))
        self.command('restore', '--snapshot', snapshot, '--target', self.target, *key, error=True)
        return snapshot

    def test_local_backup_isolated_restore_and_tamper(self):
        with patch.object(b, 'clusters', return_value=self.controls):
            snapshot = self.roundtrip(False)
        original = snapshot.read_bytes()
        for payload in (original[:-1], original + b'!', original[:38] + b'X' + original[39:],
                        original.replace(b'config', b'../bad', 1)):
            snapshot.write_bytes(payload)
            failed = self.output / 'absent'
            self.command('restore', '--target', failed, '--snapshot', snapshot, error=True)
            self.assertFalse(failed.exists())

    def test_encrypted_roundtrip_and_wrong_key(self):
        try:
            import nacl.bindings
        except ImportError:
            self.skipTest('Run with PyNaCl to exercise authenticated backup')
        with patch.object(b, 'clusters', return_value=self.controls):
            snapshot = self.roundtrip(True)
        original = snapshot.read_bytes()
        self.assertNotIn(b'PRIVATE', original)
        self.assertNotIn(b'MEDIA-CONTENT', original)
        self.assertNotIn(b'pg_control', original)
        wrong = self.base / 'wrong.key'
        self.command('keygen', '--key-file', wrong)
        self.command('verify', '--snapshot', snapshot, '--key-file', wrong, error=True)
        self.command('verify', '--snapshot', snapshot, error=True)
        for payload in (original[:-1], original + b'!', original[:100] + bytes([original[100] ^ 1]) + original[101:]):
            snapshot.write_bytes(payload)
            self.command('verify', '--snapshot', snapshot, '--key-file', self.key, error=True)

    def test_unsafe_destination_key_and_member_names(self):
        for location in (self.root / 'models', self.root / 'data', self.root, self.base):
            self.command('create', '--destination', location, '--local-only', error=True)
        self.command('keygen', '--key-file', self.root / 'local.key', error=True)
        for value in ('', '..', '../bad', 'a//b', '.', '/bad', 'd/:', 'C:/a', 'con', 'foo.', 'x ',
                      '//server/path', r'x\y', 'foo:ads', 'nul.db', 'test\x00'):
            with self.subTest(name=value), self.assertRaises(b.BackupError):
                b.safe_name(value)

    def test_only_local_default_can_create_missing_directories(self):
        self.output.rmdir()
        default = self.output / 'local-backups'
        with patch.object(b, 'clusters', return_value=self.controls):
            self.command('create', '--destination', self.output / 'other', '--local-only', error=True)
            self.assertFalse(self.output.exists())
            made = self.command('create', '--destination', default, '--local-only')
            self.assertTrue(Path(made['snapshot']).is_relative_to(default))
            self.command('verify', '--snapshot', made['snapshot'])

    @unittest.skipUnless(os.name == 'nt', 'Junctions are a Windows path feature')
    def test_missing_backup_folder_under_junction(self):
        import _winapi
        redirected = self.base / 'outside'
        redirected.mkdir()
        self.output.rmdir()
        _winapi.CreateJunction(str(redirected), str(self.output))
        self.command('create', '--destination', self.output / 'local-backups', '--local-only', error=True)
        self.assertFalse(list(redirected.iterdir()))

    def test_stopped_cluster_checks(self):
        pid = self.root / 'data/postgres/postmaster.pid'
        pid.write_bytes(b'1')
        self.command('create', '--destination', self.output, '--local-only', error=True)
        self.assertEqual(pid.read_bytes(), b'1')
        pid.unlink()
        running = subprocess.CompletedProcess([], 0, stdout=b'Database cluster state: in production\n', stderr=b'')
        with patch.object(subprocess, 'run', return_value=running):
            self.command('create', '--destination', self.output, '--local-only', error=True)
        self.assertFalse(list(self.output.iterdir()))

    def test_mid_copy_changes_leave_no_published_snapshot(self):
        archive = b.archive

        def mutate(*args):
            archive(*args)
            (self.root / '.env').write_bytes(b'changed')

        with patch.object(b, 'clusters', return_value=self.controls), patch.object(b, 'archive', side_effect=mutate):
            self.command('create', '--destination', self.output, '--local-only', error=True)
        self.assertFalse(list(self.output.rglob('*.backup')))

    def test_insufficient_disk_space_is_rejected(self):
        disk = shutil.disk_usage(self.output)._replace(free=0)
        with patch.object(b, 'clusters', return_value=self.controls), patch.object(shutil, 'disk_usage', return_value=disk):
            self.command('create', '--destination', self.output, '--local-only', error=True)
        self.assertFalse(list(self.output.iterdir()))

    def test_links_rejected(self):
        link = self.root / 'data/unsafe-link'
        try:
            link.symlink_to(self.root / '.env')
        except OSError:
            if os.name != 'nt':
                self.skipTest('Local account lacks symlink privileges')
            import _winapi
            _winapi.CreateJunction(str(self.output), str(link))
        with self.assertRaises(b.BackupError):
            b.inventory(self.root)

    def test_corrupt_sqlite_fails_restore_without_replacing_target(self):
        self.journal.write_bytes(b'not a database')
        with patch.object(b, 'clusters', return_value=self.controls):
            made = self.command('create', '--destination', self.output, '--local-only')
            self.command('restore', '--target', self.target, '--snapshot', made['snapshot'], error=True)
        self.assertFalse(self.target.exists())

    def test_uncheckpointed_commit_is_counted_without_touching_original_journal(self):
        fixture = self.base / 'fixture.sqlite'
        with closing(sqlite3.connect(fixture)) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('CREATE TABLE track_outbox(id INTEGER PRIMARY KEY)')
            db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            db.executemany('INSERT INTO track_outbox VALUES(?)', [(1,), (2,)])
            db.commit()
            for suffix in ('', '-wal', '-shm'):
                shutil.copyfile(Path(str(fixture) + suffix), Path(str(self.journal) + suffix))
        before = b.inventory(self.root)
        with patch.object(b, 'clusters', return_value=self.controls):
            made = self.command('create', '--destination', self.output, '--local-only')
            restored = self.command('restore', '--target', self.target, '--snapshot', made['snapshot'])
        self.assertEqual(restored['pending_outbox'], 2)
        self.assertEqual(before, b.inventory(self.root))
        for suffix in ('', '-wal', '-shm'):
            source = Path(str(self.journal) + suffix)
            self.assertEqual((self.target / source.relative_to(self.root)).read_bytes(), source.read_bytes())

    @unittest.skipUnless(b.PG_CONTROL.is_file(), 'Requires bundled PostgreSQL')
    def test_real_stopped_postgres_pair(self):
        for rel in b.CLUSTERS:
            cluster = self.root / rel
            # Retain fake sentinel files in this disposable fixture only.
            cluster.rename(cluster.with_name('fake'))
            subprocess.run([b.PG_CONTROL.with_name('initdb.exe'), '-D', cluster,
                            '-U', 'test_admin', '--auth=reject', '--locale=C', '--no-sync'],
                           check=True, capture_output=True, timeout=120)
        self.roundtrip(False)


if __name__ == '__main__':
    unittest.main()
