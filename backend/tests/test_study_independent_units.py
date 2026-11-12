"""Independent shutdown contract checks with real stores, threads and OS leases.

Only package generation is replaced: an event-controlled fake represents work
that cannot observe cooperative cancellation until its next boundary.
"""
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from uuid import uuid4

from study_tools.contracts import digest, new_study
from study_tools.spool import check_cancelled
from traffic_api.study_package_jobs import PackageJobs
from traffic_api.study_store import StudyConflict, StudyStore


class PackageShutdownOwnershipTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = StudyStore(self.root)
        self.study = new_study('Generated shutdown mechanics ONLY', 'No field evidence')
        self.study['readiness_request'] = None
        self.store.create(self.study)
        self.entered = Event()
        self.release = Event()
        self.calls = []

        def generate(document, package_id=None):
            self.calls.append(package_id)
            self.entered.set()
            if not self.release.wait(5):
                raise TimeoutError('Test did not release the fake generation boundary')
            check_cancelled()
            return {
                'package_id': package_id,
                'study_id': document['study_id'],
                'revision': document['revision'],
                'input_sha256': digest(document),
                'files': [],
                'downloads': [],
            }

        self.owner = PackageJobs(self.store, generate)
        self.observer = PackageJobs(StudyStore(self.root), generate)
        self.addCleanup(self._stop_workers)

    def _stop_workers(self):
        # Release before joining so a failed assertion cannot leak a worker or
        # leave Windows file handles open when TemporaryDirectory cleans up.
        self.release.set()
        for jobs in (self.owner, self.observer):
            self.assertTrue(jobs.close(cancel=True, timeout=2)['worker_stopped'])

    def _start_blocked_job(self):
        job_id = str(uuid4())
        self.owner.submit(self.study['study_id'], job_id, 1)
        self.assertTrue(self.entered.wait(2), 'Worker never entered generation')
        return job_id

    def _assert_other_manager_cannot_take_lease(self, job_id):
        record = self.observer.get(self.study['study_id'], job_id)
        self.assertEqual(record['state'], 'running')
        self.assertIsNone(record['manifest'])
        with self.assertRaisesRegex(StudyConflict, 'already running'):
            self.observer.submit(self.study['study_id'], str(uuid4()), 1)
        with self.assertRaisesRegex(StudyConflict, 'already running'):
            with self.observer.synchronous():
                self.fail('Synchronous export entered while another worker owns the lease')

    def test_zero_wait_cancellation_keeps_lease_until_worker_observes_cancellation(self):
        job_id = self._start_blocked_job()
        self.assertEqual(self.owner.close(cancel=True, timeout=0), {'worker_stopped': False})

        self._assert_other_manager_cannot_take_lease(job_id)
        reattached = self.observer.submit(self.study['study_id'], job_id, 1)
        self.assertEqual(reattached['state'], 'running')
        self.assertEqual(self.calls, [job_id])

        self.release.set()
        self.assertEqual(self.owner.close(cancel=False, timeout=2), {'worker_stopped': True})
        stopped = self.observer.get(self.study['study_id'], job_id)
        self.assertEqual(stopped['state'], 'interrupted')
        self.assertIsNone(stopped['manifest'])
        self.assertIn('interrupted', stopped['error'])
        self.assertEqual(self.observer.submit(self.study['study_id'], job_id, 1), stopped)
        self.assertEqual(self.calls, [job_id], 'Reattachment must never rerun interrupted work')
        with self.observer.synchronous():
            pass  # The actual lease becomes available only after worker exit.

    def test_zero_wait_without_cancellation_stops_admission_but_allows_completion(self):
        job_id = self._start_blocked_job()
        self.assertEqual(self.owner.close(cancel=False, timeout=0), {'worker_stopped': False})
        with self.assertRaisesRegex(StudyConflict, 'shutting down'):
            self.owner.submit(self.study['study_id'], str(uuid4()), 1)
        self._assert_other_manager_cannot_take_lease(job_id)

        self.release.set()
        self.assertEqual(self.owner.close(cancel=False, timeout=2), {'worker_stopped': True})
        completed = self.observer.get(self.study['study_id'], job_id)
        self.assertEqual(completed['state'], 'completed')
        self.assertIsNone(completed['error'])
        self.assertEqual(completed['manifest']['package_id'], job_id)
        self.assertEqual(completed['manifest']['input_sha256'], digest(self.study))
        self.assertEqual(self.owner.submit(self.study['study_id'], job_id, 1), completed)
        self.assertEqual(self.calls, [job_id])
        with self.observer.synchronous():
            pass


if __name__ == '__main__':
    unittest.main()
