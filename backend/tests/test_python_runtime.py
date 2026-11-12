"""The permitted CPython runs the selected locked environment's packages."""
import json
from pathlib import Path
import subprocess
import unittest

from traffic_api.python_runtime import python_command


class PythonRuntimeTests(unittest.TestCase):
    def test_environment_imports_and_prefix_are_preserved_without_redirect_launcher(self):
        root = Path(__file__).resolve().parents[2]
        environment = root/'backend/.venv'
        command = python_command(environment/'Scripts/python.exe', [
            '-c', 'import json,sys,fastapi;print(json.dumps({"prefix":sys.prefix,"module":fastapi.__file__}))',
        ])
        result = subprocess.run(command, capture_output=True, text=True, check=True, timeout=15)
        evidence = json.loads(result.stdout)
        self.assertEqual(Path(evidence['prefix']).resolve(), environment.resolve())
        self.assertTrue(Path(evidence['module']).resolve().is_relative_to(environment.resolve()))
