"""Opt-in wrapper for authorized local isolated-schema turning checks."""
import os
from pathlib import Path
import sys
import unittest
from sqlalchemy.engine import make_url

root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(root / 'backend' / 'src'))
sys.path.insert(0, str(root / 'backend' / 'tests'))
# Settings are consulted only here, never by the isolated-schema helper or tests.
from traffic_api.settings import settings
url = make_url(settings.database_url)
assert url.host in {'127.0.0.1', 'localhost', '::1'} and (url.port or 5432) == 5432 and url.database == 'traffic'
os.environ['TEST_DATABASE_URL'] = settings.database_url
suite = unittest.defaultTestLoader.loadTestsFromNames(sys.argv[1:] or ['test_turning_intervals', 'test_turning_api', 'test_turning_migration'])
result = unittest.TextTestRunner(verbosity=2).run(suite)
sys.exit(not result.wasSuccessful())
