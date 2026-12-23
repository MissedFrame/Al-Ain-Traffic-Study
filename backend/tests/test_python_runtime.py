"""The permitted CPython runs the selected locked environment's packages."""
import json
import os
from pathlib import Path
import subprocess
import unittest

from traffic_api.python_runtime import environment_python, python_command


class PythonRuntimeTests(unittest.TestCase):
    def test_environment_imports_and_prefix_are_preserved_without_redirect_launcher(self):
        root = Path(__file__).resolve().parents[2]
        environment = root/'backend/.venv'
        command = python_command(environment_python(environment), [
            '-c', 'import json,sys,fastapi;print(json.dumps({"prefix":sys.prefix,"module":fastapi.__file__}))',
        ])
        result = subprocess.run(command, capture_output=True, text=True, check=True, timeout=15)
        evidence = json.loads(result.stdout)
        self.assertEqual(Path(evidence['prefix']).resolve(), environment.resolve())
        self.assertTrue(Path(evidence['module']).resolve().is_relative_to(environment.resolve()))

    def test_environment_interpreter_follows_the_host_layout(self):
        environment = Path('project/.venv')
        self.assertEqual(environment_python(environment, windows=True), environment/'Scripts/python.exe')
        self.assertEqual(environment_python(environment, windows=False), environment/'bin/python')
        self.assertEqual(environment_python(environment), environment_python(environment, windows=os.name == 'nt'))

    def test_other_hosts_launch_the_environment_interpreter_directly(self):
        python = environment_python(Path('project/.venv'), windows=False)
        self.assertEqual(python_command(python, ['-c', 'pass']), [str(python), '-c', 'pass'])
