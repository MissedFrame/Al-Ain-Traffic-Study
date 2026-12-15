"""Safety checks for the disposable backend test runner. No server is started."""

from contextlib import ExitStack
from contextvars import Context
import os
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from postgres_test_helper import migrated_engine, migrated_targets


with patch.object(sys, 'path', sys.path.copy()):
    runner = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'scripts/run-backend-tests.py'))


class IsolatedBackendRunnerTests(unittest.TestCase):
    def test_plain_discovery_cannot_redirect_migrated_suites_to_an_existing_database(self):
        with patch.dict(os.environ, TEST_DATABASE_URL='postgresql://unrelated'):
            with self.assertRaisesRegex(unittest.SkipTest, 'run-backend-tests'):
                Context().run(migrated_engine, 'prototype_demo')

    def test_failed_suite_restores_the_previous_engines(self):
        original = object()
        with migrated_targets({'speed_timing': original}):
            with self.assertRaises(KeyError):
                with migrated_targets({'prototype_demo': object()}):
                    migrated_engine('speed_timing')
            self.assertIs(migrated_engine('speed_timing'), original)

    def test_wrong_database_or_host_rejected_before_connecting(self):
        with patch.object(runner['psycopg'], 'connect') as connect, ExitStack() as stack:
            for url in ('postgresql://test_admin@localhost:12345/postgres',
                        'postgresql://test_admin@127.0.0.1:12345/other',
                        'postgresql://test_admin@127.0.0.1:12345/postgres?host=other'):
                with self.subTest(url=url), patch.dict(os.environ, TEST_DATABASE_URL=url):
                    with self.assertRaisesRegex(RuntimeError, 'administrator'):
                        runner['provision'](stack, Path('unused'), 'unused', 'unused', 'head')
            connect.assert_not_called()

    def test_mismatched_directory_or_port_blocks_all_ddl(self):
        address = 'postgresql://test_admin@127.0.0.1:12345/postgres'
        with TemporaryDirectory() as tmp, ExitStack() as stack, \
                patch.dict(os.environ, TEST_DATABASE_URL=address), \
                patch.object(runner['psycopg'], 'connect') as connect:
            expected = Path(tmp).resolve()
            query = connect.return_value.__enter__.return_value.execute
            for directory, port in ((expected / 'other', 12345), (expected, 12346)):
                with self.subTest(directory=directory, port=port):
                    query.reset_mock()
                    query.return_value.fetchone.return_value = (str(directory), port)
                    with self.assertRaisesRegex(RuntimeError, 'cluster or port'):
                        runner['provision'](stack, expected, 'unused', 'unused', 'head')
                    query.assert_called_once()
                    self.assertTrue(query.call_args.args[0].startswith('SELECT'))
