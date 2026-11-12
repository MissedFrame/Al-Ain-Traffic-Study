"""Run opt-in tests in disposable schemas on this project's loopback PostgreSQL.

The connection string is kept in-process. Tests must use the isolated-schema
helper; this runner does not migrate or reset the application's public schema.
"""
import argparse
import os
from pathlib import Path
import unittest

from sqlalchemy.engine import make_url
from traffic_api.settings import settings


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pattern',default='test_*.py')
    args=parser.parse_args()
    url=make_url(settings.database_url)
    if url.get_backend_name()!='postgresql' or url.host not in {'localhost','127.0.0.1','::1'}:
        parser.error('Only the configured loopback PostgreSQL is permitted')
    os.environ['TEST_DATABASE_URL']=url.render_as_string(hide_password=False)
    os.environ['CI']='true'
    os.environ['CUDA_VISIBLE_DEVICES']=''
    os.environ['YOLO_AUTOINSTALL']='false'
    root=Path(__file__).resolve().parents[1]
    suite=unittest.defaultTestLoader.discover(str(root/'backend/tests'),pattern=args.pattern)
    result=unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__=='__main__':
    raise SystemExit(main())
