"""Ensure a release excludes the local WebView2 profile after operator use."""
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile


class OperatorPackageTests(unittest.TestCase):
    def test_program_excludes_portable_profile_and_marker(self):
        files = runpy.run_path(str(Path(__file__).resolve().parents[1] / "package-workstation.py"))["files"]
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        operator = root / "output/desktop/Operator"
        profile = operator / "UserData/WebView2"
        profile.mkdir(parents=True)
        (operator / ".portable").touch()
        (operator / "AlAin.Operator.exe").touch()
        (profile / "Preferences").touch()
        (profile.parent / "Workspace.json").touch()
        with patch.dict(files.__globals__, ROOT=root):
            self.assertEqual(list(files(operator, False)), [operator / "AlAin.Operator.exe"])

    def test_runtime_is_relocatable_and_omits_machine_specific_entry_points(self):
        tools = runpy.run_path(str(Path(__file__).resolve().parents[1] / "package-workstation.py"))
        pack = tools["pack"]
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        template = root / tools["PYTHON"] / "Lib/venv/scripts/nt"
        scripts = root / "backend/.venv/Scripts"
        template.mkdir(parents=True)
        scripts.mkdir(parents=True)
        for name in ("python.exe", "pythonw.exe"):
            (template / name).write_bytes(b"portable")
        for name in ("activate.bat", "activate", "python.exe", "pythonw.exe", "console.exe"):
            (scripts / name).write_bytes(b"developer path")
        (scripts / "native.dll").write_bytes(b"dll")
        (scripts.parent / "pyvenv.cfg").write_text("home = developer path\n")
        bundle = root / "runtime.zip"
        with patch.dict(pack.__globals__, ROOT=root):
            pack(bundle, ["backend/.venv"], True)
        with ZipFile(bundle) as z:
            self.assertEqual(set(z.namelist()), {"backend/.venv/pyvenv.cfg",
                "backend/.venv/Scripts/python.exe", "backend/.venv/Scripts/pythonw.exe",
                "backend/.venv/Scripts/native.dll"})
            self.assertEqual(z.read("backend/.venv/pyvenv.cfg"), b"home = @RUNTIME@\n")
            for name in ("python.exe", "pythonw.exe"):
                self.assertEqual(z.read("backend/.venv/Scripts/" + name), b"portable")
