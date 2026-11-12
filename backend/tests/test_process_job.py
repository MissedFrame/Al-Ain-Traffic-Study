"""Test process cleanup using harmless Python sleepers, never a camera."""
import os
import subprocess
import sys
import unittest

from traffic_api.process_job import ProcessJob


@unittest.skipUnless(os.name == "nt", "Windows Job Object behavior")
class WindowsJobTests(unittest.TestCase):
    def test_close_job_kills_owned_child_only(self):
        args = [sys.executable, "-c", "import time; time.sleep(30)"]
        owned = subprocess.Popen(args, creationflags=subprocess.CREATE_NO_WINDOW)
        unrelated = subprocess.Popen(args, creationflags=subprocess.CREATE_NO_WINDOW)
        job = None
        try:
            job = ProcessJob(owned)
            self.assertIsNone(owned.poll())
            job.close()
            owned.wait(timeout=5)
            self.assertIsNotNone(owned.returncode)
            self.assertIsNone(unrelated.poll())
            job.close()  # Idempotent cleanup.
        finally:
            if job is not None:
                job.close()
            for process in (owned, unrelated):
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
