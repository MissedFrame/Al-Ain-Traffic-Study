"""Stored schema2 compatibility only: temp metadata and in-process HTTP, no DB/media."""
import copy
from pathlib import Path
import tempfile
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from study_tools.contracts import new_study, canonical, digest
from traffic_api.study_store import StudyStore, StudyConflict
from traffic_api.study_api import create_study_router


def document():
    value = new_study('Synthetic policy roundtrip ONLY', 'No field evidence')
    value.update(schema_version=2, data_kind='synthetic', readiness_request=None,
        day_comparison={'schema_version': 1, 'weekday_iso_days': [1, 2, 3, 4, 5],
                        'weekend_iso_days': [6, 7], 'excluded_local_dates': []})
    return value


class StoredComparisonCompatibilityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = StudyStore(self.root)

    def test_store_preserves_schema2_policy_and_revision_conflicts_without_mutating_inputs(self):
        original = document()
        before = canonical(original)
        self.store.create(original)
        self.assertEqual(canonical(self.store.read(original['study_id'])), before)
        revised = copy.deepcopy(original)
        revised['day_comparison']['excluded_local_dates'] = ['2026-11-11']
        changed = self.store.update(original['study_id'], revised, 1)
        self.assertEqual(changed['revision'], 2)
        self.assertEqual(changed['day_comparison']['excluded_local_dates'], ['2026-11-11'])
        self.assertNotEqual(digest(changed), digest(original))
        self.assertEqual(canonical(original), before)
        self.assertEqual(revised['revision'], 1)
        with self.assertRaises(StudyConflict):
            self.store.update(original['study_id'], revised, 1)
        self.assertEqual(self.store.read(original['study_id']), changed)

    def test_http_roundtrip_and_invalid_policy_leave_saved_revision_unchanged(self):
        # Only metadata create/read/update/list routes are called. No session factory
        # is installed; evaluate/package/recording/job/media routes are never called.
        app = FastAPI()
        router = create_study_router(project_root=self.root, require_control=lambda: None,
                                     session_factory=None, allowed_origins={'http://127.0.0.1:18084'})
        app.include_router(router)
        self.addCleanup(lambda: self.assertTrue(router.study_package_jobs.close(timeout=1)['worker_stopped']))
        original = document()
        with TestClient(app, client=('127.0.0.1', 50123)) as client:
            created = client.post('/api/studies', json=original)
            self.assertEqual(created.status_code, 200, created.text)
            self.assertEqual(created.json()['study'], original)
            url = '/api/studies/' + original['study_id']
            self.assertEqual(client.get(url).json()['study'], original)
            self.assertEqual(client.get('/api/studies').json()['items'], [original])
            invalid = copy.deepcopy(original)
            invalid['day_comparison']['weekend_iso_days'] = [5, 6, 7]
            rejected = client.put(url, json={'expected_revision': 1, 'study': invalid})
            self.assertEqual(rejected.status_code, 422, rejected.text)
            self.assertEqual(client.get(url).json()['study'], original)
            edited = copy.deepcopy(original)
            edited['day_comparison']['excluded_local_dates'] = ['2026-11-11']
            updated = client.put(url, json={'expected_revision': 1, 'study': edited})
            self.assertEqual(updated.status_code, 200, updated.text)
            saved = updated.json()['study']
            self.assertEqual(saved['revision'], 2)
            self.assertEqual(saved['day_comparison'], edited['day_comparison'])
            self.assertEqual(client.get(url).json()['study'], saved)
            self.assertEqual(client.put(url, json={'expected_revision': 1, 'study': edited}).status_code, 409)


if __name__ == '__main__':
    unittest.main()
