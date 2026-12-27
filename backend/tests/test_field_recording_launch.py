"""The recording review child starts from the UVH-26 interpreter of the host layout."""
from functools import partial
import unittest
from unittest.mock import patch

from traffic_api import field_recording


class ReviewLaunchTests(unittest.TestCase):
    def test_review_interpreter_follows_the_host_layout(self):
        environment = field_recording.ROOT / ".toolchain/uvh26/.venv"
        for windows, layout in ((True, "Scripts/python.exe"), (False, "bin/python")):
            with (self.subTest(windows=windows),
                  patch.object(field_recording, "environment_python",
                               partial(field_recording.environment_python, windows=windows)),
                  patch.object(field_recording, "python_command", return_value=["python"]) as command,
                  patch.object(field_recording.subprocess, "run")):
                field_recording.review_batch([])
                self.assertEqual(command.call_args.args[0], environment / layout)
                self.assertEqual(command.call_args.args[1],
                                 [str(field_recording.ROOT / "scripts/field-recording-review.py")])


if __name__ == "__main__":
    unittest.main()
