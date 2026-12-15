"""No real PostgreSQL process or network connections in these failure tests."""
from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

script = Path(__file__).resolve().parents[2] / 'scripts/check-live-review.py'
spec = importlib.util.spec_from_file_location('check_live_review', script)
review = importlib.util.module_from_spec(spec)
with patch.object(sys, 'path', sys.path.copy()):
    spec.loader.exec_module(review)


@contextmanager
def sandbox():
    with TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        pg = root / '.toolchain/postgresql/pgsql/bin'
        pg.mkdir(parents=True)
        for exe in ('initdb.exe', 'pg_ctl.exe', 'postgres.exe'):
            (pg / exe).touch()
        with patch.object(review, 'ROOT', root), patch.object(review, 'gettempdir', return_value=root):
            yield root


class ReplaySafety(unittest.TestCase):
    def test_reject_invalid_id_missing_input_and_unverified_summary(self):
        with sandbox() as root:
            sid = uuid4()
            source = root / 'output/vision/live-replays' / str(sid)
            source.mkdir(parents=True)
            with self.assertRaises(ValueError):
                review._prepare('../escape', {})
            with self.assertRaises(ValueError):
                review._prepare(sid, {})
            for name in ('observations.ndjson', 'events.json'):
                (source / name).touch()
            metadata = dict(session=str(sid), mode='gpu', limited=False, test_only=True,
                            runtime=dict(simulated_live=True), line={})
            for changed in ({'test_only': False}, {'limited': True}, {'session': str(uuid4())},
                            {'line': {'other': True}}, {'mode': 'cpu'}, {'runtime': {}}):
                (source / 'summary.json').write_text(json.dumps(metadata | changed))
                with self.assertRaises(ValueError):
                    review._prepare(sid, {})
            (source / 'summary.json').write_text(json.dumps(metadata))
            self.assertEqual(review._prepare(sid, {}), (source, metadata))

    def test_busy_port_never_connects_or_stops_other_server(self):
        calls = []

        def invoke(command, **kwargs):
            calls.append(command)
            data = Path(command[2])
            self.assertIsNone(os.getenv('PGHOSTADDR'))
            self.assertIsNone(os.getenv('TEST_DATABASE_URL'))
            if command[0].endswith('initdb.exe'):
                data.mkdir()
                (data / 'PG_VERSION').touch()
            elif command[-1] == 'start':
                raise subprocess.CalledProcessError(1, command)
            else:
                self.assertEqual(command[-1], 'status')
                return subprocess.CompletedProcess(command, 3)

        with sandbox() as root, patch.dict(os.environ, PGHOSTADDR='other', TEST_DATABASE_URL='unrelated'), \
                patch.object(review.subprocess, 'run', side_effect=invoke), \
                patch.object(review.psycopg, 'connect') as connect, patch.object(review.socket, 'socket'):
            with self.assertRaises(subprocess.CalledProcessError), review.temporary_database():
                self.fail('Reached database despite startup failure')
            connect.assert_not_called()
            self.assertTrue(any(cmd[-1] == 'start' for cmd in calls))
            self.assertEqual(os.environ['TEST_DATABASE_URL'], 'unrelated')
            self.assertEqual(os.environ['PGHOSTADDR'], 'other')
            self.assertFalse(any(root.glob('alain-replay-check-*')))

    def test_unknown_shutdown_retains_cluster(self):
        def fake_start(folder, pg, ctl, port):
            (folder / 'db').mkdir()
            (folder / 'db/PG_VERSION').touch()

        with sandbox(), patch.object(review, '_start', fake_start), \
                patch.object(review.subprocess, 'run', return_value=subprocess.CompletedProcess([], 4)):
            with self.assertRaisesRegex(RuntimeError, 'Cannot confirm'), review.temporary_database() as folder:
                pass
            self.assertTrue((folder / 'db/PG_VERSION').exists())
