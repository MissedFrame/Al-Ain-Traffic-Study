"""The UVH-26 installer selects host tools without changing the Windows path."""

from pathlib import Path
import runpy
import unittest
from unittest.mock import patch


SETUP = runpy.run_path(str(Path(__file__).resolve().parents[1] / "setup-uvh26.py"))
VENV = Path("assets/.venv")


class HostToolchainTests(unittest.TestCase):
    def test_windows_uses_the_checkout_toolchain_only_when_complete(self):
        with patch.object(Path, "is_file", return_value=True):
            self.assertEqual(SETUP["host_toolchain"](windows=True),
                             (str(SETUP["WINDOWS_UV"]), str(SETUP["WINDOWS_PYTHON"])))
        with patch.object(Path, "is_file", return_value=False):
            self.assertIsNone(SETUP["host_toolchain"](windows=True))

    def test_other_hosts_use_uv_from_path_with_the_pinned_version(self):
        with patch("shutil.which", return_value="/usr/bin/uv"):
            self.assertEqual(SETUP["host_toolchain"](windows=False), ("/usr/bin/uv", "3.12"))
        with patch("shutil.which", return_value=None):
            self.assertIsNone(SETUP["host_toolchain"](windows=False))

    def test_environment_interpreter_follows_the_host_layout(self):
        self.assertEqual(SETUP["environment_python"](VENV, windows=True), VENV / "Scripts/python.exe")
        self.assertEqual(SETUP["environment_python"](VENV, windows=False), VENV / "bin/python")

    def test_windows_verification_keeps_the_isolated_launcher(self):
        command = SETUP["verification_command"](VENV, "cuda", python="python.exe", windows=True)
        self.assertEqual(command[:3], ["python.exe", "-I", "-S"])
        self.assertEqual(Path(command[3]).name, "run-python.py")
        self.assertEqual(command[-2:], [SETUP["RUNTIME_CHECK"], "cuda"])

    def test_other_hosts_verify_with_the_environment_interpreter(self):
        command = SETUP["verification_command"](VENV, "cpu", python="3.12", windows=False)
        self.assertEqual(command, [VENV / "bin/python", "-c", SETUP["RUNTIME_CHECK"], "cpu"])


if __name__ == "__main__":
    unittest.main()
