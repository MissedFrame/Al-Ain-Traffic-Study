"""Native dashboard cluster ownership and terminal lifetime checks."""
from contextlib import contextmanager
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from traffic_api import local_postgres as pg


ROOT = Path(__file__).resolve().parents[2]
PG_BIN = ROOT / '.toolchain/postgresql/pgsql/bin'


class OwnershipTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.data = self.root / 'data' / 'pg'
        self.data.mkdir(parents=True)
        self.log = self.root / 'data' / 'postgres.log'
        self.port = 49201

    def identity(self, pid=321, port=49201, started=100):
        (self.data / 'postmaster.pid').write_text(
            f'{pid}\n{self.data}\n{started}\n{port}\n\n127.0.0.1\n\nready\n', encoding='utf-8')

    @contextmanager
    def control(self, *codes):
        responses = [subprocess.CompletedProcess([], code) for code in codes]
        with patch.object(pg.subprocess, 'run', side_effect=responses) as calls:
            yield calls

    def cluster(self):
        return pg._cluster('pg_ctl', self.data, self.port, self.log)

    def test_existing_server_is_never_stopped(self):
        self.identity()
        with self.control(0) as calls:
            with self.cluster():
                pass
            self.assertEqual(calls.call_count, 1)

    def test_wrong_existing_server_fails_closed(self):
        self.identity(port=self.port + 1)
        with self.control(0) as calls, self.assertRaisesRegex(RuntimeError, 'identity'):
            with self.cluster():
                self.fail('unexpected server accepted')

    def test_failure_after_start_requests_fast_shutdown(self):
        self.identity()
        with self.control(3, 0, 0) as calls:
            with self.assertRaisesRegex(ValueError, 'migration'):
                with self.cluster():
                    raise ValueError('migration failed')
            commands = [c.args[0] for c in calls.call_args_list]
            self.assertEqual([cmd[-1] for cmd in commands], ['status', 'start', 'stop'])
            self.assertIn('fast', commands[-1])
            self.assertIn('-w', commands[-1])

    def test_new_postmaster_with_same_pid_is_left_alone(self):
        self.identity()
        with self.control(3, 0) as calls:
            with self.assertRaisesRegex(RuntimeError, 'restarted independently'):
                with self.cluster():
                    self.identity(started=110)
            self.assertEqual(calls.call_count, 2)

    def test_pg_ctl_failure_is_not_a_successful_stop(self):
        self.identity()
        with self.control(3, 0, 1), self.assertRaisesRegex(RuntimeError, 'shutdown failed'):
            with self.cluster():
                pass

    def test_external_data_is_rejected_before_process_creation(self):
        with self.assertRaisesRegex(RuntimeError, 'checkout-local'):
            with pg.managed_postgres(self.root / 'other', self.data, self.port, self.log):
                self.fail('unexpected cluster accepted')


@unittest.skipUnless(os.name == 'nt' and (PG_BIN / 'initdb.exe').is_file(),
                     'requires local Windows PostgreSQL binaries')
class NativeLifecycleTests(unittest.TestCase):
    def test_clean_exit_exception_and_terminated_client_on_disposable_cluster(self):
        base = ROOT / 'data'
        base.mkdir(exist_ok=True)
        self.assertEqual(base.resolve(), base)
        with tempfile.TemporaryDirectory(dir=base, prefix='pg lifecycle ') as folder:
            data = Path(folder) / 'pg'
            log = data.parent / 'postgres.log'
            password = data.parent / 'init.password'
            password.write_text(secrets.token_hex(24) + '\n', encoding='ascii')
            subprocess.run([PG_BIN / 'initdb.exe', '-D', data, '-U', 'test_admin',
                            '--pwfile=' + str(password), '--auth=scram-sha-256', '--locale=C',
                            '--encoding=UTF8'], check=True, capture_output=True)
            password.unlink()
            with socket.socket() as probe:
                probe.bind(('127.0.0.1', 0))
                port = probe.getsockname()[1]

            def stopped():
                return not (data / 'postmaster.pid').exists() and subprocess.run(
                    [PG_BIN / 'pg_ctl.exe', '-D', data, 'status'], capture_output=True).returncode == 3

            with self.assertRaisesRegex(ValueError, 'app startup'):
                with pg.managed_postgres(ROOT, data, port, log):
                    raise ValueError('app startup failed')
            self.assertTrue(stopped())

            script = """
from pathlib import Path
import sys, time
sys.path.insert(0, str(Path.cwd() / 'backend/src'))
from traffic_api.local_postgres import managed_postgres
with managed_postgres(Path.cwd(), Path(sys.argv[1]), int(sys.argv[2]), Path(sys.argv[3])):
    print('ready', flush=True)
    time.sleep(60)
"""
            with subprocess.Popen([sys.executable, '-I', '-S', '-c', script, data, str(port), log],
                                  cwd=ROOT, stdout=subprocess.PIPE) as task:
                try:
                    self.assertEqual(task.stdout.readline().strip(), b'ready')
                    with self.assertRaisesRegex(RuntimeError, 'Another task'):
                        with pg.managed_postgres(ROOT, data, port, log):
                            self.fail('duplicate owner')
                finally:
                    task.kill()
            deadline = time.monotonic() + 15
            while not stopped() and time.monotonic() < deadline:
                time.sleep(.1)
            self.assertTrue(stopped())
            with pg.managed_postgres(ROOT, data, port, log):
                self.assertEqual(int(pg._identity(data, port)[3]), port)
            self.assertTrue(stopped())
            self.assertNotIn('database system was interrupted', log.read_text(errors='replace'))
