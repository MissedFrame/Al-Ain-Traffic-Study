"""Exercise backend tests on a new loopback PostgreSQL cluster, without existing databases."""

import argparse
from contextlib import ExitStack
import os
from pathlib import Path
import runpy
import secrets
import sys
import unittest

from alembic import command
from alembic.config import Config
import psycopg
from psycopg import sql
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url


ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / 'backend/tests'
sys.path[:0] = [str(TESTS), str(ROOT / 'backend/src')]

from postgres_test_helper import migrated_targets  # noqa: E402


MIGRATED_SUITES = (
    'test_operator_reviews.OperatorReviewPostgresTests',
    'test_prototype_workflow_api.PrototypeWorkflowPostgresTests',
    'test_speed_timing_postgres.SpeedTimingPostgresTests',
)


def provision(stack, directory, name, owner, revision):
    """Create a fresh database and migrate as its non-superuser owner."""
    admin = make_url(os.environ['TEST_DATABASE_URL'])
    if (admin.host != '127.0.0.1' or not admin.port or admin.username != 'test_admin'
            or admin.database != 'postgres' or admin.query):
        raise RuntimeError('Expected the isolated PostgreSQL test administrator')
    password = secrets.token_hex(32)
    with psycopg.connect(host=admin.host, port=admin.port, dbname=admin.database,
                         user=admin.username, password=admin.password, connect_timeout=5,
                         autocommit=True) as conn:
        actual = conn.execute("SELECT current_setting('data_directory'), inet_server_port()").fetchone()
        if Path(actual[0]).resolve() != directory or actual[1] != admin.port:
            raise RuntimeError('Unexpected cluster or port, refusing to provision tests')
        conn.execute(sql.SQL('CREATE ROLE {} LOGIN PASSWORD {}').format(
            sql.Identifier(owner), sql.Literal(password)))
        conn.execute(sql.SQL('CREATE DATABASE {} OWNER {}').format(
            sql.Identifier(name), sql.Identifier(owner)))

    engine = create_engine(admin.set(database=name, username=owner, password=password))
    stack.callback(engine.dispose)
    with engine.begin() as connection:
        identity = connection.execute(text(
            "SELECT current_database(), current_user, inet_server_port(), host(inet_server_addr())"
        )).one()
        if identity != (name, owner, admin.port, '127.0.0.1'):
            raise RuntimeError('Unexpected migrated test database identity')
        cfg = Config(str(ROOT / 'backend/alembic.ini'))
        cfg.attributes['connection'] = connection
        command.upgrade(cfg, revision)
        resolved = connection.execute(text('SELECT version_num FROM alembic_version')).scalar_one()
        print(f'Isolated database {name} migrated to {resolved}', flush=True)
    return engine


def isolate_local_state(stack, folder):
    """Keep application lifespans away from installed logs and pending work."""
    import logging
    from unittest.mock import patch
    from traffic_api import settings as config

    runtime = folder / 'test-runtime'
    runtime.mkdir()
    stack.enter_context(patch.object(config, 'RUNTIME_DATA', runtime))
    stack.enter_context(patch.object(config.settings, 'track_outbox_path', runtime / 'tracks.sqlite3'))
    # main constructs the default ASGI app at import. The runner must set
    # the private queue and journal locations before test discovery.
    if 'traffic_api.main' in sys.modules:
        raise RuntimeError('Test runtime must be isolated before application import')

    def close_test_logs():
        logger = logging.getLogger('traffic_api')
        for handler in logger.handlers[:]:
            if isinstance(handler, logging.FileHandler) and Path(handler.baseFilename).is_relative_to(runtime):
                logger.removeHandler(handler)
                handler.close()
    stack.callback(close_test_logs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--migrated-only', action='store_true',
                      help='Only run the three suites requiring specific migrated databases.')
    mode.add_argument('--with-live-gpu', action='store_true',
                      help='Also run simulated CUDA checks (requires demo clip and rectangular detector).')
    args = parser.parse_args()
    # The same utility used for replay checks owns startup, environment isolation,
    # verified shutdown and removal of the temporary cluster.
    temporary_database = runpy.run_path(str(ROOT / 'scripts/check-live-review.py'))['temporary_database']
    ffmpeg_bin = ROOT / '.toolchain/ffmpeg/bin'
    if ffmpeg_bin.is_dir():
        os.environ['PATH'] = str(ffmpeg_bin) + os.pathsep + os.environ.get('PATH', '')
    os.environ['PYTHON_DOTENV_DISABLED'] = '1'
    os.environ['ALAIN_TEST_LIVE_GPU'] = '1' if args.with_live_gpu else '0'
    with temporary_database() as folder, ExitStack() as stack:
        data = folder / 'db'
        review = provision(stack, data, 'prototype_demo', 'prototype_owner', '1b0d83ef5c72')
        speed = provision(stack, data, 'speed_timing', 'speed_owner', '0a9c72de4b61')
        ordinary = provision(stack, data, 'traffic_test', 'traffic_app', 'head')
        url = ordinary.url.render_as_string(hide_password=False)
        os.environ.update(TEST_DATABASE_URL=url, DATABASE_URL=url)
        isolate_local_state(stack, folder)
        with migrated_targets({'prototype_demo': review, 'speed_timing': speed}):
            loader = unittest.TestLoader()
            tests = (loader.loadTestsFromNames(MIGRATED_SUITES) if args.migrated_only
                     else loader.discover(str(TESTS)))
            result = unittest.TextTestRunner(verbosity=2).run(tests)
            return 0 if result.wasSuccessful() and result.testsRun else 1


if __name__ == '__main__':
    sys.exit(main())
