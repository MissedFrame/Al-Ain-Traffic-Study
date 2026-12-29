"""Regression tests for the assembled Studio process allowlist."""

import hashlib
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
import runpy
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4


ASSEMBLER = runpy.run_path(str(Path(__file__).resolve().parents[1]/'assemble-studio-imports.py'))
PILOT = runpy.run_path(str(Path(__file__).resolve().parents[1]/'studio_recording_pilot.py'))


class StudioOverlayTests(unittest.TestCase):
    def test_live_controller_overlay_is_backend_only_and_exact(self):
        module = 'traffic_api.live_run_controller'
        self.assertEqual(ASSEMBLER['OVERLAYS'][module], 'backend/src/traffic_api/live_run_controller.py')
        temporary = self.enterContext(TemporaryDirectory(prefix='studio-overlay-'))
        runtime = Path(temporary).resolve()
        source = runtime/'application'/f'{module}.py'
        source.parent.mkdir()
        content = b'first_page = True\n'
        source.write_bytes(content)
        metadata = {'path': str(source), 'sha256': sha256(content).hexdigest()}
        imports = SimpleNamespace(meta_path=[])
        exec(ASSEMBLER['OVERLAY_HOOK'], {'U': runtime, 'Path': Path, 'sys': imports,
            'hashlib': hashlib, 'importlib': importlib, '_profile_cfg': {'studio_overlays': {module: metadata}}})
        finder, = imports.meta_path
        self.assertEqual(Path(finder.find_spec(module).origin), source)
        self.assertIsNone(finder.find_spec('traffic_api.live_frame_protocol'))
        source.write_bytes(b'changed = True\n')
        with self.assertRaisesRegex(RuntimeError, 'overlay differs'):
            finder.find_spec(module)

    def test_fast_decoder_avoids_waiting_for_multiple_small_frames(self):
        repo = Path(__file__).resolve().parents[2]
        predecessor = (repo / 'vision/native_file_decoder.py').read_text(encoding='utf-8')
        temporary = self.enterContext(TemporaryDirectory(prefix='studio-fast-transport-'))
        source = Path(temporary) / 'fast_decoder.py'
        source.write_text(ASSEMBLER['fast_decoder_transport'](predecessor), encoding='utf-8')
        decoder = runpy.run_path(str(source))

        cases = [(None, 'read1'), ((16, 16), 'read1'), ((1920, 1080), 'read')]
        for shape, method in cases:
            with self.subTest(shape=shape):
                stdout = SimpleNamespace(read=Mock(), read1=Mock())
                selected = getattr(stdout, method)
                unselected = stdout.read1 if method == 'read' else stdout.read
                selected.side_effect = [b'pixels', b'']
                container = SimpleNamespace(_shape=shape, _process=SimpleNamespace(stdout=stdout),
                    _stop=SimpleNamespace(is_set=lambda: False), _raw=object(), _offer=Mock(), _fail=Mock())
                decoder['_Container']._pump_raw(container)

                self.assertEqual(selected.call_count, 2)
                selected.assert_called_with(65536)
                unselected.assert_not_called()
                self.assertEqual([call.args for call in container._offer.call_args_list],
                                 [(container._raw, b'pixels'), (container._raw, decoder['_EOF'])])
                container._fail.assert_not_called()


class StudioProcessPolicyTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory(prefix='studio-policy-'))
        self.workspace = Path(temporary).resolve()
        runtime = self.workspace/'studio-imports-runtime-test'
        runtime.mkdir()
        self.policy = {'__file__': str(runtime/'studio_import_policy.py')}
        exec(compile(ASSEMBLER['POLICY'], self.policy['__file__'], 'exec'), self.policy)
        probe = self.workspace/'approved programs/ffprobe.exe'
        probe.parent.mkdir()
        probe.write_bytes(b'pinned probe')
        ffmpeg = probe.with_name('ffmpeg.exe')
        ffmpeg.write_bytes(b'pinned decoder')
        self.project = self.workspace/'verify/project'
        self.project.mkdir(parents=True)
        model = self.policy['MODEL']
        model.parent.mkdir(parents=True)
        model.write_bytes(b'pinned model')
        self.policy['MODEL_SHA'] = sha256(model.read_bytes()).hexdigest()
        input_id = 'import-' + uuid4().hex
        self.source = self.workspace/'recording-imports'/input_id/'source.mp4'
        self.source.parent.mkdir(parents=True)
        self.source.write_bytes(b'immutable import')
        self.staged = self.source.parent.with_name('.staging-' + input_id)/'source.mp4'
        self.staged.parent.mkdir()
        self.staged.write_bytes(self.source.read_bytes())
        self.probe, self.ffmpeg = probe, ffmpeg
        self.policy['configure']({'studio_import_release': {'schema_version': 1,
            'probe': {'path': str(probe), 'sha256': sha256(probe.read_bytes()).hexdigest()}},
            'studio_overlays': {}, 'native_decoder': {'executable': {'path': str(ffmpeg),
            'sha256': sha256(ffmpeg.read_bytes()).hexdigest()},
            'argv': [str(ffmpeg), '-hwaccel', 'none', '-i', 'original.mp4', 'pipe:1']}})

    def test_windows_probe_has_no_executable_override(self):
        command = subprocess.list2cmdline(self.policy['probe_argv'](self.probe, self.staged))
        admit = self.policy['admit_backend_child']
        self.assertTrue(admit(None, command, None, None))
        with self.assertRaises(ValueError):
            admit(str(self.ffmpeg), command, None, None)
        with self.assertRaises(ValueError):
            admit(None, command + ' -version', None, None)
        with self.assertRaises(ValueError):
            admit(None, command, str(self.project), None)
        self.assertFalse(admit(None, 'lscpu', None, None))

    def test_probe_rejects_nonstaged_source_and_changed_binary(self):
        command = subprocess.list2cmdline(self.policy['probe_argv'](self.probe, self.source))
        with self.assertRaises(ValueError):
            self.policy['admit_backend_child'](None, command, None, None)
        self.probe.write_bytes(b'changed probe')
        command = subprocess.list2cmdline(self.policy['probe_argv'](self.probe, self.staged))
        with self.assertRaises(ValueError):
            self.policy['admit_backend_child'](None, command, None, None)

    def test_recording_pilot_is_bound_to_exact_child_and_private_request(self):
        runtime = self.policy['U']
        release = self.policy['CFG']['studio_import_release']
        release['recording_pilot'] = {}
        for key, name in (('entry', 'studio_recording_pilot.py'), ('config', 'recording-pilot.json')):
            path = runtime / name
            path.write_bytes(b'local test input')
            release['recording_pilot'][key] = {'path': str(path), 'sha256': sha256(path.read_bytes()).hexdigest()}
        run_id, projection_id, request_id = str(uuid4()), 'a' * 64, str(uuid4())
        run = self.workspace / 'runs' / run_id
        run.mkdir(parents=True)
        argv, request = self.policy['pilot_command'](run_id, projection_id, request_id)
        request.write_text('{}', encoding='utf-8')
        admit = self.policy['admit_backend_child']
        with patch.dict(self.policy['os'].environ, {'SYSTEMROOT': 'C:/Windows', 'DATABASE_URL': 'unused'}, clear=True):
            env = self.policy['pilot_environment'](run_id, projection_id, request_id)
            self.assertNotIn('DATABASE_URL', env)
            self.assertTrue(Path(env['TEMP']).is_relative_to(run))
            command = subprocess.list2cmdline(argv)
            self.assertTrue(admit(None, command, str(self.project), env))
            self.assertRaises(ValueError, admit, None, command + ' --extra', str(self.project), env)
            self.assertRaises(ValueError, admit, None, command, str(self.project), dict(env, HF_HUB_OFFLINE='0'))
            (runtime / 'studio_recording_pilot.py').write_bytes(b'changed')
            self.assertRaises(ValueError, admit, None, command, str(self.project), env)

    def receipt(self, parent_environment=None):
        run_id = str(uuid4())
        session = str(uuid4())
        path = self.workspace/'integration'/f'{run_id}-import-launch.json'
        path.parent.mkdir()
        env = {'PROTOTYPE_ENV': 'vision', 'CUDA_VISIBLE_DEVICES': ''}
        if parent_environment is not None:
            env = self.policy['worker_environment'](parent_environment, self.policy['SYSTEM_KEYS'])
        env.update({self.policy['RECEIPT']: str(path), 'PROTOTYPE_WORKER_LAUNCH_RECEIPT': str(path)})
        argv = self.policy['worker_argv'](self.source, session)
        record = {'schema_version': 1, 'test_only': True, 'field_accepted': False, 'run_id': run_id,
                  'session_id': session, 'input_id': self.source.parent.name, 'source': str(self.source),
                  'cwd': str(self.project), 'argv': argv, 'input_sha256': sha256(self.source.read_bytes()).hexdigest(),
                  'bytes': self.source.stat().st_size, 'model_sha256': self.policy['imported_model']()[1],
                  'environment_sha256': self.policy['env_digest'](env), 'config_sha256': 'c' * 64}
        execution = self.policy['imported_execution_profile']()
        if execution is not None:
            record['recording_execution_profile'] = execution
        path.write_text(json.dumps(record), encoding='utf-8')
        return argv, env

    def cuda_recording(self):
        weights = self.policy['ADAPTIVE_MODEL']
        weights.parent.mkdir()
        weights.write_bytes(b'pinned adaptive weights')
        model_sha = sha256(weights.read_bytes()).hexdigest()
        self.policy['ADAPTIVE_MODEL_SHA'] = model_sha
        release = self.policy['CFG']['studio_import_release']
        release['adaptive_recording'] = {'model': {'path': str(weights), 'sha256': model_sha},
                                         'worker_overlays': {}}
        release['recording_pilot'] = {}
        packages = self.workspace/'existing-accelerator/site-packages'
        library = packages/'nvidia/cudnn/bin/cudnn64_9.dll'
        library.parent.mkdir(parents=True)
        library.write_bytes(b'pinned runtime DLL')
        manifest = self.policy['CUDA_MANIFEST']
        builder = ASSEMBLER['cuda_runtime_manifest']
        with patch.dict(builder.__globals__, {'CUDA_PACKAGE_ROOTS': ('nvidia',)}):
            manifest.write_bytes(builder(packages))
        self.policy['CUDA_PACKAGES'] = packages
        release['cuda_recording'] = {'path': str(manifest), 'sha256': sha256(manifest.read_bytes()).hexdigest()}
        self.policy['configure'](self.policy['CFG'])
        windows = str(self.workspace/'Windows')
        parent_environment = {key: str(self.workspace/key)
                              for key in (*self.policy['PROFILE_KEYS'], *self.policy['MUTABLE_KEYS'])}
        parent_environment.update(SYSTEMROOT=windows, WINDIR=windows, PATH='untrusted inherited search path')
        return packages, library, parent_environment

    def test_cuda_requires_the_adaptive_recording_pilot_before_assembly(self):
        prepare = ASSEMBLER['prepare']
        with self.assertRaisesRegex(ValueError, 'requires --adaptive-recording and --recording-pilot'):
            prepare(self.workspace, 'studio-imports-runtime-test', cuda_recording=True)
        with self.assertRaisesRegex(ValueError, 'requires --adaptive-recording and --recording-pilot'):
            prepare(self.workspace, 'studio-imports-runtime-test', adaptive_recording=True, cuda_recording=True)

    def test_cuda_bootstrap_pins_exact_worker_environment_and_runtime_files(self):
        packages, library, parent = self.cuda_recording()
        argv, env = self.receipt(parent)
        execution = self.policy['imported_execution_profile']()
        self.assertEqual(execution, {'runtime_backend': 'onnxruntime', 'requested_device': 'cuda',
            'execution_provider': 'CUDAExecutionProvider', 'device': 'cuda:0', 'use_tf32': 0,
            'runtime_manifest_sha256': sha256(self.policy['CUDA_MANIFEST'].read_bytes()).hexdigest()})
        self.assertEqual(argv[argv.index('--device') + 1], 'cuda')
        self.assertEqual(argv[argv.index('--engine') + 1], 'onnxruntime')
        self.assertEqual(argv[argv.index('--input-size') + 1], '1280')
        self.assertEqual(argv[argv.index('--cpu-core-type') + 1], 'any')
        self.assertNotIn('--allow-cpu-fallback', argv)
        self.assertNotIn('untrusted inherited search path', env['PATH'])
        self.assertEqual(env[self.policy['CUDA_MANIFEST_ENV']], execution['runtime_manifest_sha256'])

        select_packages = self.policy['cuda_worker_packages']
        admit = self.policy['admit_backend_child']
        with patch.dict(self.policy['os'].environ, parent, clear=True):
            self.assertTrue(admit(None, argv, self.project, env))
            self.assertFalse(admit(None, argv, self.project, {}))
            receipt = Path(env[self.policy['RECEIPT']])
            original = receipt.read_bytes()
            altered = dict(env, PYTHONPATH='an unapproved package directory')
            record = json.loads(original)
            record['environment_sha256'] = self.policy['env_digest'](altered)
            receipt.write_text(json.dumps(record), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'Exact CUDA recording worker environment required'):
                admit(None, argv, self.project, altered)
            receipt.write_bytes(original)
        self.assertIsNone(select_packages({'PROTOTYPE_ENV': 'vision'}, ['diagnostic']))
        with self.assertRaisesRegex(ValueError, 'must belong to an exact imported worker'):
            select_packages({self.policy['CUDA_MANIFEST_ENV']: 'a' * 64}, ['diagnostic'])
        with patch.object(Path, 'cwd', return_value=self.project):
            self.assertEqual(select_packages(env, argv[3:]), packages)
            with self.assertRaisesRegex(ValueError, 'bootstrap command differs'):
                select_packages(env, argv[3:] + ['--extra'])
            unexpected = library.with_name('extra.dll')
            unexpected.write_bytes(b'unpinned')
            with self.assertRaisesRegex(ValueError, 'Unpinned CUDA runtime entry'):
                select_packages(env, argv[3:])
            unexpected.unlink()
            library.write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError, 'Pinned CUDA runtime file differs'):
                select_packages(env, argv[3:])

    def test_cuda_bootstrap_requires_the_verified_packages_to_resolve_first(self):
        packages = self.workspace/'existing-accelerator/site-packages'
        verify = self.policy['verify_cuda_package_origins']
        with patch('importlib.util.find_spec', side_effect=lambda name: SimpleNamespace(
                origin=str(packages/name/'__init__.py'))):
            verify(packages)
        with patch('importlib.util.find_spec', return_value=SimpleNamespace(origin='unverified/__init__.py')):
            with self.assertRaisesRegex(ValueError, 'would escape the runtime manifest'):
                verify(packages)

    def test_cuda_native_decoder_stays_cpu_and_cannot_inherit_gpu_environment(self):
        _, library, parent = self.cuda_recording()
        worker, env = self.receipt(parent)
        decoder = self.policy['decode_argv'](self.source)
        self.assertEqual(decoder[decoder.index('-hwaccel') + 1], 'none')
        with patch.dict(self.policy['os'].environ, env, clear=True):
            with patch.object(Path, 'cwd', return_value=self.project):
                self.policy['worker_input'](worker[5:])
            self.policy['os'].environ['PATH'] = str(library.parent)
            native_env = self.policy['decode_environment']()
            self.assertNotIn(self.policy['CUDA_MANIFEST_ENV'], native_env)
            self.assertNotIn(self.policy['RECEIPT'], native_env)
            self.assertEqual(native_env['PATH'], env['PATH'])
            self.assertEqual(native_env['CUDA_VISIBLE_DEVICES'], '')
            admit = self.policy['admit_native_child']
            self.assertTrue(admit(None, decoder, self.project, native_env))
            with self.assertRaisesRegex(ValueError, 'native CPU decoder command differs'):
                admit(None, decoder, self.project, env)

    def test_cuda_extends_only_the_pilot_wall_clock_limit(self):
        timeout = self.policy['recording_pilot_timeout_seconds']
        self.assertEqual(timeout(), 30 * 60)
        self.cuda_recording()
        self.assertEqual(timeout(), 90 * 60)
        self.policy['CFG']['studio_import_release'].pop('cuda_recording')
        self.assertEqual(timeout(), 30 * 60)

    def test_worker_refuses_gpu_argument_and_changed_receipt_context(self):
        argv, env = self.receipt()
        command = subprocess.list2cmdline(argv)
        admit = self.policy['admit_backend_child']
        with patch.dict(self.policy['os'].environ, {}, clear=True):
            self.assertTrue(admit(None, command, str(self.project), env))
            with self.assertRaises(ValueError):
                admit(None, command.replace('--device cpu', '--device cuda'), str(self.project), env)
            with self.assertRaises(ValueError):
                admit(None, command, str(self.project), dict(env, CUDA_VISIBLE_DEVICES='0'))
            with self.assertRaises(ValueError):
                admit(None, command, str(self.workspace), env)

    def test_fast_recording_profile_pins_the_complete_cpu_command(self):
        self.assertEqual(self.policy['imported_cpu_profile'](), (6, 640, 1))
        profile = self.policy['CFG']
        profile['studio_import_release']['fast_recording'] = True
        self.policy['configure'](profile)
        self.assertEqual(self.policy['imported_cpu_profile'](), (4, 640, 3))
        argv, env = self.receipt()
        self.assertEqual(argv[argv.index('--cpu-threads') + 1], '4')
        self.assertEqual(argv[argv.index('--inference-requests') + 1], '3')
        self.assertEqual(argv[argv.index('--max-fps') + 1], '90')
        command = subprocess.list2cmdline(argv)
        admit = self.policy['admit_backend_child']
        with patch.dict(self.policy['os'].environ, {}, clear=True):
            self.assertTrue(admit(None, command, str(self.project), env))
            with self.assertRaises(ValueError):
                admit(None, command.replace('--inference-requests 3', '--inference-requests 1'), str(self.project), env)
            with self.assertRaises(ValueError):
                admit(None, command.replace('--max-fps 90', '--max-fps 30'), str(self.project), env)
            profile['studio_import_release']['fast_recording'] = False
            with self.assertRaisesRegex(ValueError, 'receipt binding differs'):
                admit(None, command, str(self.project), env)

    def test_adaptive_import_profile_pins_model_tracker_and_worker_sources(self):
        weights = self.policy['ADAPTIVE_MODEL']
        weights.parent.mkdir()
        weights.write_bytes(b'local test medium weights')
        pin = sha256(weights.read_bytes()).hexdigest()
        self.policy['ADAPTIVE_MODEL_SHA'] = pin
        test_module = weights.parent / 'test_adaptive_worker_overlay.py'
        test_module.write_text('imported_only = True\n', encoding='utf-8')
        release = self.policy['CFG']['studio_import_release']
        release['adaptive_recording'] = {'model': {'path': str(weights), 'sha256': pin},
            'worker_overlays': {'test_adaptive_worker_overlay': {'path': str(test_module),
                                'sha256': sha256(test_module.read_bytes()).hexdigest()}}}
        self.assertEqual(self.policy['imported_model'](), (weights, pin))
        self.assertEqual(self.policy['imported_cpu_profile'](), (6, 1280, 1))
        argv, env = self.receipt()
        self.assertEqual(argv[argv.index('--weights') + 1], str(weights))
        self.assertEqual(argv[argv.index('--input-size') + 1], '1280')
        self.assertEqual(argv[argv.index('--tracker-profile') + 1], 'confirmed-relative-center')
        self.assertEqual(self.policy['imported_analysis_profile']()['model_sha256'], pin)
        with patch.dict(self.policy['os'].environ, {}, clear=True):
            admit = self.policy['admit_backend_child']
            self.assertTrue(admit(None, argv, str(self.project), env))
            with self.assertRaises(ValueError):
                admit(None, argv[:-2], str(self.project), env)
        with patch.object(sys, 'meta_path', []):
            self.policy['install_import_worker_overlays']()
            finder, = sys.meta_path
            self.assertIsNone(finder.find_spec('unrelated'))
            self.assertEqual(Path(finder.find_spec('test_adaptive_worker_overlay').origin), test_module)
            test_module.write_text('imported_only = False\n', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'Pinned imported worker differs'):
                finder.find_spec('test_adaptive_worker_overlay')

    def test_pending_pilot_preserves_its_sealed_policy_after_profile_switch(self):
        run = self.workspace
        manifest = run / 'manifest.json'
        status = run / 'status.json'

        def save(policy):
            policy_field = {} if policy is None else {'recording_pilot_policy': policy}
            manifest.write_text(json.dumps(policy_field), encoding='utf-8')
            status.write_text(json.dumps({**policy_field,
                'run_manifest_sha256': sha256(manifest.read_bytes()).hexdigest()}), encoding='utf-8')

        check_policy = PILOT['recording_policy']
        save(None)
        self.assertIsNone(check_policy(run, 'adaptive'))
        self.assertIsNone(check_policy(run, 'uvh26'))
        save('adaptive')
        self.assertEqual(check_policy(run, 'adaptive'), 'adaptive')
        self.assertEqual(check_policy(run, 'uvh26'), 'adaptive')
        with self.assertRaisesRegex(ValueError, 'unavailable in this runtime'):
            check_policy(run, None)
        save('uvh26')
        self.assertEqual(check_policy(run, 'uvh26'), 'uvh26')
        with self.assertRaisesRegex(ValueError, 'UVH-26 recording classification is unavailable'):
            check_policy(run, 'adaptive')
        for index, policy in enumerate(PILOT['UVH26_POLICIES']):
            save(policy)
            self.assertEqual(check_policy(run, PILOT['DEFAULT_UVH26_POLICY']), policy)
            for older in PILOT['UVH26_POLICIES'][:index]:
                with self.subTest(policy=policy, older=older), self.assertRaisesRegex(ValueError, 'unavailable'):
                    check_policy(run, older)
        manifest.write_text('{}', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'does not match the sealed run'):
            check_policy(run, 'adaptive')

    def test_uvh26_child_selects_cuda_before_loading_the_detector(self):
        project = self.workspace
        runtime = project / 'scripts/studio_recording_pilot.py'
        run_id = '10000000-0000-4000-8000-000000000001'
        request_id = '20000000-0000-4000-8000-000000000002'
        run = project / 'data/studio/runs' / run_id
        run.mkdir(parents=True)
        manifest = b'{"recording_pilot_policy":"uvh26"}'
        (run / 'manifest.json').write_bytes(manifest)
        (run / 'status.json').write_text(json.dumps({'recording_pilot_policy': 'uvh26',
            'run_manifest_sha256': sha256(manifest).hexdigest()}), encoding='utf-8')
        (run / f'.pilot-request-{request_id}.json').write_text('{"fixture": true}', encoding='utf-8')

        def classify(run_path, trajectory, facts, repo_root, *, device):
            self.assertEqual((run_path, repo_root, device), (run, project, 'cuda'))
            self.assertEqual(trajectory.stem, 'a' * 64)
            self.assertEqual(facts, {'fixture': True})
            self.assertEqual(PILOT['os'].environ['CUDA_VISIBLE_DEVICES'], '0')
            return {'payload': {'rows': [{'study_class': 'LV'}]}}

        entry = PILOT['main']
        with (patch.dict(entry.__globals__, {'__file__': str(runtime)}),
              patch.dict(PILOT['os'].environ, {'CUDA_VISIBLE_DEVICES': '', 'ALAIN_UVH26_DEVICE': 'cuda'}),
              patch.object(sys, 'argv', [str(runtime), '--source-checkout', run_id, 'a' * 64, request_id]),
              patch.object(sys, 'prefix', str(project / '.toolchain/uvh26/.venv')),
              patch.object(sys, 'dont_write_bytecode', True), patch.object(sys, 'addaudithook'),
              patch('study_classification.recording_uvh26.run_observed_uvh26', side_effect=classify) as score):
            self.assertEqual(entry(), 0)
            score.assert_called_once()

    def test_zero_shot_policy_needs_a_runtime_that_offers_it(self):
        check_policy = PILOT['recording_policy']
        self.assertEqual(PILOT['ZERO_SHOT_POLICIES'], ('siglip2_zero_shot', 'siglip2_trained_head'))
        for policy in PILOT['ZERO_SHOT_POLICIES']:
            run = self.workspace / f'{policy}-run'
            run.mkdir()
            manifest = json.dumps({'recording_pilot_policy': policy}).encode()
            (run / 'manifest.json').write_bytes(manifest)
            (run / 'status.json').write_text(json.dumps({'recording_pilot_policy': policy,
                'run_manifest_sha256': sha256(manifest).hexdigest()}), encoding='utf-8')
            self.assertEqual(check_policy(run, PILOT['DEFAULT_UVH26_POLICY'], True), policy)
            for offered in (False, None, 'yes'):
                with (self.subTest(policy=policy, offered=offered),
                      self.assertRaisesRegex(ValueError, 'Zero-shot recording classification is unavailable')):
                    check_policy(run, PILOT['DEFAULT_UVH26_POLICY'], offered)
            with self.assertRaisesRegex(ValueError, 'Zero-shot recording classification is unavailable'):
                check_policy(run, PILOT['DEFAULT_UVH26_POLICY'])

    def test_zero_shot_child_selects_its_device_and_requires_its_own_runtime(self):
        project = self.workspace
        runtime = project / 'scripts/studio_recording_pilot.py'
        run_id = '10000000-0000-4000-8000-000000000003'
        request_id = '20000000-0000-4000-8000-000000000004'
        run = project / 'data/studio/runs' / run_id
        run.mkdir(parents=True)
        manifest = b'{"recording_pilot_policy":"siglip2_zero_shot"}'
        (run / 'manifest.json').write_bytes(manifest)
        (run / 'status.json').write_text(json.dumps({'recording_pilot_policy': 'siglip2_zero_shot',
            'run_manifest_sha256': sha256(manifest).hexdigest()}), encoding='utf-8')
        (run / f'.pilot-request-{request_id}.json').write_text('{"fixture": true}', encoding='utf-8')

        def classify(run_path, trajectory, facts, repo_root, *, device):
            self.assertEqual((run_path, repo_root, device), (run, project, 'cuda'))
            self.assertEqual(trajectory.stem, 'a' * 64)
            self.assertEqual(facts, {'fixture': True})
            self.assertEqual(PILOT['os'].environ['CUDA_VISIBLE_DEVICES'], '0')
            return {'payload': {'rows': [{'study_class': 'HV'}], 'policy': {'policy_id': 'zero_shot_track_v2'},
                                'processing': {'scored_views': 5}}}

        entry = PILOT['main']
        with (patch.dict(entry.__globals__, {'__file__': str(runtime)}),
              patch.dict(PILOT['os'].environ, {'CUDA_VISIBLE_DEVICES': '', 'ALAIN_ZERO_SHOT_DEVICE': 'cuda'}),
              patch.object(sys, 'argv', [str(runtime), '--source-checkout', run_id, 'a' * 64, request_id]),
              patch.object(sys, 'dont_write_bytecode', True), patch.object(sys, 'addaudithook'),
              patch('study_classification.recording_zero_shot.run_observed_zero_shot', side_effect=classify) as score):
            with patch.object(sys, 'prefix', str(project / '.toolchain/uvh26/.venv')):
                with self.assertRaisesRegex(ValueError, 'isolated zero-shot recording classification runtime'):
                    entry()
            score.assert_not_called()
            with patch.object(sys, 'prefix', str(project / '.toolchain/crop-classifiers/.venv')):
                self.assertEqual(entry(), 0)
            score.assert_called_once()

    def test_decoder_accepts_only_receipt_file_and_cpu_vector(self):
        worker, env = self.receipt()
        argv = self.policy['decode_argv'](self.source)
        admit = self.policy['admit_native_child']
        with patch.dict(self.policy['os'].environ, env, clear=True):
            with self.assertRaisesRegex(ValueError, 'admission required'):
                admit(None, subprocess.list2cmdline(argv), str(self.project), env)
            with patch.object(Path, 'cwd', return_value=self.project):
                self.policy['worker_input'](worker[5:])
            self.policy['os'].environ['PATH'] = 'OpenCV prepended folder'
            self.assertEqual(self.policy['decode_environment'](), env)
            self.assertTrue(admit(None, subprocess.list2cmdline(argv), str(self.project), env))
            with self.assertRaises(ValueError):
                admit(None, subprocess.list2cmdline(argv), str(self.project), dict(self.policy['os'].environ))
            wrong = self.policy['decode_argv'](self.staged)
            with self.assertRaises(ValueError):
                admit(None, subprocess.list2cmdline(wrong), str(self.project), env)
            argv[argv.index('none')] = 'cuda'
            with self.assertRaises(ValueError):
                admit(None, subprocess.list2cmdline(argv), str(self.project), env)


if __name__ == '__main__':
    unittest.main()
