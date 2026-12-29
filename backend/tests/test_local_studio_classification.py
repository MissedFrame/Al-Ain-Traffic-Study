"""The source Study dashboard dispatches according to each sealed run's classifier."""

from functools import partial
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from study_classification.uvh26_detector import ASSET_DIRECTORY, ASSETS, SOURCE_ARCHIVE
from traffic_api import local_studio
from traffic_api.python_runtime import environment_python


class LocalStudioClassificationTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.private = self.root / local_studio.STUDIO_ROOT
        self.run_directory = self.private / 'runs' / 'f3cb24dc-83e1-4ef2-b30a-590ad2f41efc'
        self.run_directory.mkdir(parents=True)
        self.trajectory = self.private / 'trajectory-cache' / ('a' * 64 + '.ndjson')
        self.tinyclip = environment_python(self.root / 'vision-openvino/.venv')
        self.uvh26 = environment_python(self.root / ASSET_DIRECTORY / '.venv')
        self.zero_shot = environment_python(self.root / '.toolchain/crop-classifiers/.venv')
        self.zero_shot_manifest = self.root / '.toolchain/studio-zero-shot-runtime.json'
        self.run_pilot = local_studio.pilot_runner(self.root, self.tinyclip, {'CUDA_VISIBLE_DEVICES': ''})

    def seal(self, policy):
        manifest = {} if policy is None else {'recording_pilot_policy': policy}
        data = json.dumps(manifest).encode()
        (self.run_directory / 'manifest.json').write_bytes(data)
        (self.run_directory / 'status.json').write_text(
            json.dumps({**manifest, 'run_manifest_sha256': hashlib.sha256(data).hexdigest()}),
            encoding='utf-8',
        )

    def prepare_uvh26(self, device):
        assets = self.root / ASSET_DIRECTORY
        for path in (self.uvh26, assets / '.venv/pyvenv.cfg', assets / SOURCE_ARCHIVE,
                     *(assets / name for name in ASSETS)):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        (self.root / local_studio.UVH26_RUNTIME_MANIFEST).write_text(
            json.dumps({'schema_version': 1, 'device': device}), encoding='utf-8',
        )

    def prepare_tinyclip(self):
        for path in (self.private / 'tinyclip/model.safetensors',
                     self.root / '.toolchain/studio-pilot/transformers/__init__.py'):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()

    def prepare_zero_shot(self, device):
        from study_classification.zero_shot_scorer import SIGLIP2

        for path in (self.zero_shot, self.zero_shot.parents[1] / 'pyvenv.cfg',
                     *(SIGLIP2.directory(self.root) / name for name in SIGLIP2.files)):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        self.zero_shot_manifest.write_text(json.dumps({'schema_version': 1, 'device': device}), encoding='utf-8')

    def assert_launched(self, interpreter, device):
        facts = {'sealed': 'fixture'}
        with (patch.object(local_studio, 'python_command', side_effect=lambda p, args: [str(p), *args]) as command,
              patch.object(local_studio.subprocess, 'Popen') as launch,
              patch.object(local_studio, 'ProcessJob')):
            launch.return_value.__enter__.return_value.wait.return_value = 0
            self.run_pilot(self.run_directory, self.trajectory, facts, lambda: False)
        args = command.call_args.args
        self.assertEqual(args[0], interpreter)
        self.assertEqual(args[1][1:4], ['--source-checkout', self.run_directory.name, self.trajectory.stem])
        self.assertEqual(launch.call_args.kwargs['env'].get('ALAIN_UVH26_DEVICE'), device)
        self.assertEqual(list(self.run_directory.glob('.pilot-request-*.json')), [])

    def test_default_and_legacy_uvh26_policies_use_the_provisioned_device(self):
        from scripts.studio_recording_pilot import DEFAULT_UVH26_POLICY, UVH26_POLICIES
        from study_classification.recording_uvh26 import UVH26_RECORDING_POLICIES

        self.assertEqual(DEFAULT_UVH26_POLICY, 'uvh26_revised_matching')
        self.assertEqual(UVH26_POLICIES, UVH26_RECORDING_POLICIES)
        self.prepare_tinyclip()
        for policy in UVH26_POLICIES:
            self.seal(policy)
            for device in ('cuda', 'cpu'):
                with self.subTest(policy=policy, device=device):
                    self.prepare_uvh26(device)
                    self.assert_launched(self.uvh26, device)

    def test_zero_shot_runs_use_the_crop_classifier_runtime_and_its_device(self):
        self.prepare_uvh26('cuda')
        self.prepare_tinyclip()
        for policy, device in (('siglip2_zero_shot', 'cuda'), ('siglip2_zero_shot', 'cpu'),
                               ('siglip2_trained_head', 'cuda'), ('siglip2_trained_head', 'cpu')):
            with self.subTest(policy=policy, device=device):
                self.seal(policy)
                self.prepare_zero_shot(device)
                facts = {'sealed': 'fixture'}
                with (patch.object(local_studio, 'python_command', side_effect=lambda p, args: [str(p), *args]) as command,
                      patch.object(local_studio.subprocess, 'Popen') as launch,
                      patch.object(local_studio, 'ProcessJob')):
                    launch.return_value.__enter__.return_value.wait.return_value = 0
                    self.run_pilot(self.run_directory, self.trajectory, facts, lambda: False)
                self.assertEqual(command.call_args.args[0], self.zero_shot)
                environment = launch.call_args.kwargs['env']
                self.assertEqual(environment.get('ALAIN_ZERO_SHOT_DEVICE'), device)
                self.assertNotIn('ALAIN_UVH26_DEVICE', environment)
                self.assertEqual(list(self.run_directory.glob('.pilot-request-*.json')), [])

    def test_missing_zero_shot_runtime_fails_even_with_other_classifiers_available(self):
        self.seal('siglip2_zero_shot')
        self.prepare_uvh26('cuda')
        self.prepare_tinyclip()
        with patch.object(local_studio.subprocess, 'Popen') as launch:
            with self.assertRaisesRegex(RuntimeError, 'provision the zero-shot classifier'):
                self.run_pilot(self.run_directory, self.trajectory, {}, lambda: False)
            self.prepare_zero_shot('cuda')
            self.zero_shot.unlink()
            with self.assertRaisesRegex(RuntimeError, 'Zero-shot runtime is incomplete'):
                self.run_pilot(self.run_directory, self.trajectory, {}, lambda: False)
            self.zero_shot_manifest.write_text('{"schema_version": 1, "device": "mps"}')
            with self.assertRaisesRegex(RuntimeError, 'receipt is invalid'):
                self.run_pilot(self.run_directory, self.trajectory, {}, lambda: False)
        launch.assert_not_called()

    def test_new_recordings_use_uvh26_unless_the_setting_opts_in(self):
        choose = local_studio.recording_classification_policy
        self.assertEqual(choose(self.root, {}), 'uvh26_revised_matching')
        self.assertEqual(choose(self.root, {'ALAIN_RECORDING_CLASSIFIER': 'uvh26_revised_matching'}),
                         'uvh26_revised_matching')
        with self.assertRaisesRegex(RuntimeError, 'ALAIN_RECORDING_CLASSIFIER must be'):
            choose(self.root, {'ALAIN_RECORDING_CLASSIFIER': 'adaptive'})
        with self.assertRaisesRegex(RuntimeError, 'provision the zero-shot classifier'):
            choose(self.root, {'ALAIN_RECORDING_CLASSIFIER': 'siglip2_zero_shot'})
        with self.assertRaisesRegex(RuntimeError, 'provision the zero-shot classifier'):
            choose(self.root, {'ALAIN_RECORDING_CLASSIFIER': 'siglip2_trained_head'})
        self.prepare_zero_shot('cuda')
        self.assertEqual(choose(self.root, {'ALAIN_RECORDING_CLASSIFIER': 'siglip2_zero_shot'}), 'siglip2_zero_shot')
        self.assertEqual(choose(self.root, {'ALAIN_RECORDING_CLASSIFIER': 'siglip2_trained_head'}), 'siglip2_trained_head')

    def test_uvh26_interpreter_follows_the_host_layout(self):
        environment = self.root / ASSET_DIRECTORY / '.venv'
        for windows, layout in ((True, 'Scripts/python.exe'), (False, 'bin/python')):
            with (self.subTest(windows=windows),
                  patch.object(local_studio, 'environment_python', partial(environment_python, windows=windows))):
                self.uvh26 = environment / layout
                self.prepare_uvh26('cuda')
                self.assertEqual(local_studio.uvh26_runtime(self.root), (self.uvh26, 'cuda'))
                self.uvh26.unlink()
                with self.assertRaisesRegex(RuntimeError, 'runtime is incomplete'):
                    local_studio.uvh26_runtime(self.root)

    def test_legacy_runs_stay_on_the_existing_tinyclip_interpreter(self):
        self.prepare_uvh26('cuda')
        self.prepare_tinyclip()
        for policy in (None, 'adaptive'):
            with self.subTest(policy=policy):
                self.seal(policy)
                self.assert_launched(self.tinyclip, None)

    def test_missing_uvh26_fails_even_with_legacy_assets_available(self):
        self.seal('uvh26')
        self.prepare_tinyclip()
        with patch.object(local_studio.subprocess, 'Popen') as launch:
            with self.assertRaisesRegex(RuntimeError, 'provision the UVH-26 classifier'):
                self.run_pilot(self.run_directory, self.trajectory, {}, lambda: False)
        launch.assert_not_called()

    def test_legacy_with_no_tinyclip_assets_returns_unavailable(self):
        self.seal('adaptive')
        self.prepare_uvh26('cuda')
        with patch.object(local_studio.subprocess, 'Popen') as launch:
            self.run_pilot(self.run_directory, self.trajectory, {}, lambda: False)
        launch.assert_not_called()

    def test_policy_manifest_disagreement_cannot_dispatch_to_either_classifier(self):
        self.seal('uvh26')
        status = self.run_directory / 'status.json'
        status.write_text(status.read_text().replace('uvh26', 'adaptive'), encoding='utf-8')
        with patch.object(local_studio.subprocess, 'Popen') as launch:
            with self.assertRaises(ValueError):
                self.run_pilot(self.run_directory, self.trajectory, {}, lambda: False)
        launch.assert_not_called()
