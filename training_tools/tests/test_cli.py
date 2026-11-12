"""Public CLI acceptance on isolated synthetic clips, never live training data."""
from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from training_tools.tests.fixtures import make_video_fixture

PROJECT = Path(__file__).resolve().parents[2]
BASE = PROJECT / '.toolchain/python/cpython-3.12-windows-x86_64-none/python.exe'
SMOKE_REPORTS = {}


class TrainingCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='cpu-cli-test-only-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'dataset'
        self.fixture = make_video_fixture(self.root)
        self.settings = Path(self.temp.name) / 'settings.json'
        config = json.loads((PROJECT / 'config/training/default-training.json').read_text())
        config['training'].update(epochs=1, batch_size=4, threads=2, patience=1,
                                  input_size=224, max_steps=1, seed=9)
        self.settings.write_text(json.dumps(config))

    def run_script(self, script, *args, isolated=True):
        command = [str(BASE), '-I', '-S']
        if isolated:
            command += [str(PROJECT / 'scripts/run-python.py'), '--venv',
                        str(PROJECT / 'vision-training/.venv'), '--']
        command += [str(PROJECT / 'scripts' / f'{script}.py'), '--root', str(self.root), '--json', *args]
        process = subprocess.run(command, cwd=PROJECT, text=True, capture_output=True,
                                 timeout=180, check=False)
        try:
            report = json.loads(process.stdout)
        except json.JSONDecodeError:
            self.fail(f'CLI did not return a single JSON report: {process.stdout[:2000]}\n{process.stderr[-3000:]}')
        return process.returncode, report, process.stderr

    def test_shipped_default_configuration_constructs_the_actual_runtime_types(self):
        from training_tools.data import Preprocessing
        from training_tools.engine import TrainingSettings
        config = json.loads((PROJECT / 'config/training/default-training.json').read_text())
        settings = TrainingSettings(**config['training']).validate()
        preprocessing = Preprocessing(input_size=settings.input_size, **config['preprocessing'])
        self.assertEqual(settings.input_size, 224)
        self.assertEqual(preprocessing.manifest()['color_model'], 'RGB')
        self.assertEqual(settings.confidence_threshold, 0)

    def test_stdlib_preflight_requires_no_training_framework_and_rejects_empty_draft(self):
        (self.root / 'manifest.jsonl').write_bytes(b'')
        (self.root / 'split_manifest.jsonl').write_bytes(b'')
        code, report, _ = self.run_script('check_cpu_training', isolated=False)
        self.assertEqual(code, 1, report)
        self.assertFalse(report['valid'])
        self.assertFalse((self.root / 'runs').exists())

    def test_active_camera_refuses_training_before_creating_outputs(self):
        from training_tools.cli import main
        buffer = io.StringIO()
        with patch('training_tools.cli.live_activity', return_value={'reachable': True, 'busy': True}), redirect_stdout(buffer):
            code = main('train', ['--root', str(self.root), '--run-id', 'blocked',
                                  '--settings', str(self.settings), '--json'])
        report = json.loads(buffer.getvalue())
        self.assertEqual(code, 1, report)
        self.assertFalse(report['valid'])
        self.assertFalse((self.root / 'runs').exists())

    def test_both_candidates_train_and_export_through_public_cli_at_224(self):
        for candidate in ('mobilenet_v3_small', 'yolov8n_cls'):
            with self.subTest(candidate=candidate):
                run_id = candidate.replace('_', '-')
                code, report, stderr = self.run_script('train_cpu_classifier',
                    '--run-id', run_id, '--candidate', candidate, '--settings', str(self.settings), '--export')
                self.assertEqual(code, 0, str(report) + '\n' + stderr[-3000:])
                self.assertTrue(report['valid'], report)
                SMOKE_REPORTS[candidate] = report
                self.assertFalse(report['selected_for_release'])
                self.assertFalse(report['final_test_pixels_accessed'])
                directory = self.root / 'runs' / run_id
                for name in ('model.pt', 'model.onnx', 'preprocessing.json',
                             'model-card.json', 'provenance.json', 'export-parity.json', 'run-report.json'):
                    self.assertTrue((directory / name).is_file(), name)
                card = json.loads((directory / 'model-card.json').read_text())
                self.assertEqual(card['class_order'], ['LV', 'MV', 'HV', 'MC'])
                self.assertEqual(card['device'], 'cpu')
                self.assertEqual(card['precision'], 'float32')
                self.assertFalse(card['selected_for_release'])
                self.assertFalse(card['pretrained'])
                for name, digest in report['artifact_hashes'].items():
                    self.assertEqual(hashlib.sha256((directory / name).read_bytes()).hexdigest(), digest)
                checkpoint_before = (directory / 'model.pt').read_bytes()
                repeated, second, _ = self.run_script('train_cpu_classifier',
                    '--run-id', run_id, '--candidate', candidate, '--settings', str(self.settings))
                self.assertEqual(repeated, 1, second)
                self.assertEqual((directory / 'model.pt').read_bytes(), checkpoint_before)

    def test_settings_changed_after_real_training_quarantines_without_completion(self):
        from training_tools.cli import main
        from training_tools.engine import train_model as actual_train
        def train_then_mutate(*args, **kwargs):
            result = actual_train(*args, **kwargs)
            with self.settings.open('a') as output:
                output.write(' ')
            return result
        buffer = io.StringIO()
        with patch('training_tools.cli.live_activity', return_value={'reachable': True, 'busy': False}), \
             patch('training_tools.engine.train_model', side_effect=train_then_mutate), redirect_stdout(buffer):
            code = main('train', ['--root', str(self.root), '--run-id', 'changed-settings',
                                  '--settings', str(self.settings), '--json'])
        report = json.loads(buffer.getvalue())
        self.assertEqual(code, 1, report)
        directory = self.root / 'runs/changed-settings'
        self.assertTrue((directory / 'model.pt').is_file())
        self.assertEqual(json.loads((directory / 'failed.json').read_text())['status'], 'quarantined')
        self.assertFalse((directory / 'run-report.json').exists())
        self.assertFalse((directory / 'model-card.json').exists())

    def test_permission_expiring_during_real_training_is_rechecked_before_completion(self):
        from training_tools.cli import main
        from training_tools.engine import train_model as actual_train
        advanced = [False]
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                if advanced[0]:
                    value = datetime(2030, 1, 1, tzinfo=timezone.utc)
                    return value.astimezone(tz) if tz is not None else value.replace(tzinfo=None)
                return datetime.now(tz)
        def train_then_advance(*args, **kwargs):
            result = actual_train(*args, **kwargs)
            advanced[0] = True
            return result
        buffer = io.StringIO()
        with patch('training_tools.cli.live_activity', return_value={'reachable': True, 'busy': False}), \
             patch('dataset_tools.validation.datetime', Clock), \
             patch('training_tools.engine.train_model', side_effect=train_then_advance), redirect_stdout(buffer):
            code = main('train', ['--root', str(self.root), '--run-id', 'expired-permission',
                                  '--settings', str(self.settings), '--json'])
        report = json.loads(buffer.getvalue())
        self.assertEqual(code, 1, report)
        directory = self.root / 'runs/expired-permission'
        self.assertTrue((directory / 'model.pt').is_file())
        self.assertEqual(json.loads((directory / 'failed.json').read_text())['status'], 'quarantined')
        self.assertFalse((directory / 'run-report.json').exists())


if __name__ == '__main__':
    unittest.main()
