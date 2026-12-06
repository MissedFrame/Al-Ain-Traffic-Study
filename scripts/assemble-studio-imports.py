"""Prepare a versioned local Studio runtime from one verified predecessor."""

import argparse
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import re
import stat


REPO = Path(__file__).resolve().parents[1]
BASE_NAME = 'compact-live-runtime-2026-11-17'
BASE_SHA = '213f00801b7aea9ea39d3bd768501b480ed3d706ee6856d51d215b865cf3abd4'
PROFILE = 'lifecycle/decoder-launch.json'
LAUNCHER = 'lifecycle/live_decoder_launcher.py'
PYTHON = '.toolchain/python/cpython-3.12-windows-x86_64-none/python.exe'
PROBE_SHA = 'a6618e99bb58869ded3c6f37b53aa1a8d701c3591dbb7b5b317d47369c112be2'
ADAPTIVE_MODEL_SOURCE = 'models/weights/candidates/yolov8m-1280.onnx'
ADAPTIVE_MODEL_FILE = 'recording-worker/yolov8m-1280.onnx'
ADAPTIVE_MODEL_SHA = '7ee1f851e2320d5c77ae92794e9819665e17ebb4057098dd32bdd40d6bda9a57'
CUDA_PACKAGES = REPO / 'vision-gpu/.venv/Lib/site-packages'
CUDA_MANIFEST_FILE = 'recording-worker/cuda-runtime.json'
CUDA_PACKAGE_ROOTS = (
    'onnxruntime', 'onnxruntime_gpu-1.22.0.dist-info', 'nvidia',
    'nvidia_cublas_cu12-12.9.2.10.dist-info', 'nvidia_cuda_nvrtc_cu12-12.9.86.dist-info',
    'nvidia_cuda_runtime_cu12-12.9.79.dist-info', 'nvidia_cudnn_cu12-9.27.0.42.dist-info',
    'nvidia_cufft_cu12-11.4.1.4.dist-info', 'nvidia_curand_cu12-10.3.10.19.dist-info',
    'nvidia_nvjitlink_cu12-12.9.86.dist-info',
)
ADAPTIVE_WORKER_OVERLAYS = {
    'worker': 'vision/worker.py',
    'motion_tracker': 'vision/motion_tracker.py',
    'study_classification.pipeline': 'study_classification/pipeline.py',
    'study_classification.bundle': 'study_classification/bundle.py',
}
FAST_RECORDING_BINDINGS = {
    'vision/async_inference.py': '66392f26ddf78bddfa2f8f17aecef4783d20816f06d0de644c95fc4e80adbe5e',
    'vision/openvino_runtime.py': '0333c7450e21b3497af224c073f865cfdd1e8dc8bec3cfedc5859a39959c66d2',
}
OVERLAYS = {
    'traffic_api.live_run_controller': 'backend/src/traffic_api/live_run_controller.py',
    'traffic_api.operator_reviews': 'backend/src/traffic_api/operator_reviews.py',
    'traffic_api.prototype_app': 'backend/src/traffic_api/prototype_app.py',
    'traffic_api.prototype_run_controller': 'backend/src/traffic_api/prototype_run_controller.py',
    'traffic_api.prototype_run_api': 'backend/src/traffic_api/prototype_run_api.py',
    'traffic_api.recording_classification': 'backend/src/traffic_api/recording_classification.py',
    'traffic_api.recording_import': 'backend/src/traffic_api/recording_import.py',
    'traffic_api.recording_measurements': 'backend/src/traffic_api/recording_measurements.py',
    'traffic_api.recording_report': 'backend/src/traffic_api/recording_report.py',
    'traffic_api.recording_report_api': 'backend/src/traffic_api/recording_report_api.py',
    'traffic_api.recording_review': 'backend/src/traffic_api/recording_review.py',
    'traffic_api.study_snapshot': 'backend/src/traffic_api/study_snapshot.py',
    'study_tools.prototype_reports': 'study_tools/prototype_reports.py',
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def regular(path):
    for entry in (path, *path.parents):
        info = entry.lstat()
        require(not entry.is_symlink() and not getattr(info, 'st_file_attributes', 0) & 0x400,
                f'Reparse input refused: {entry}')
    require(stat.S_ISREG(path.stat().st_mode), f'Regular file required: {path}')
    return path


def checksum(path):
    with regular(path).open('rb') as source:
        return file_digest(source, 'sha256').hexdigest()


def replace_once(source, before, after):
    require(source.count(before) == 1, 'Predecessor source anchor changed: ' + before)
    return source.replace(before, after, 1)


def fast_decoder_transport(decoder):
    # Coalesce short Windows pipe reads once one frame can fill the entire read.
    # A smaller frame needs a short read so it cannot wait behind later metadata.
    decoder = replace_once(decoder, 'bufsize=0, cwd=', 'bufsize=65536, cwd=')
    return replace_once(decoder, '                chunk = self._process.stdout.read(65536)',
        '                stdout = self._process.stdout\n'
        '                shape = self._shape\n'
        '                if shape is None or shape[0] * shape[1] * 3 < 65536:\n'
        '                    chunk = stdout.read1(65536)\n'
        '                else:\n'
        '                    chunk = stdout.read(65536)')


def emit_json(value):
    return (json.dumps(value, sort_keys=True, indent=2) + '\n').encode('utf-8')


def cuda_runtime_manifest(packages):
    entries = {}
    for name in CUDA_PACKAGE_ROOTS:
        root = packages/name
        require(root.is_dir(), f'Expected installed CUDA package: {name}')
        for path in (root, *sorted(root.rglob('*'))):
            key = path.relative_to(packages).as_posix()
            if path.is_dir():
                require(path.resolve(strict=True) == path and not path.is_symlink()
                        and not getattr(path.lstat(), 'st_file_attributes', 0) & 0x400,
                        f'CUDA package directory is a reparse point: {path}')
                entries[key] = None
            else:
                entries[key] = checksum(path)
    return emit_json({'schema_version': 1, 'site_packages': str(packages),
                      'roots': sorted(CUDA_PACKAGE_ROOTS), 'entries': entries})


OVERLAY_HOOK = '''
class _StudioOverlayFinder:
    def find_spec(self, fullname, path=None, target=None):
        ref = _profile_cfg['studio_overlays'].get(fullname)
        if ref is None:
            return None
        filename = U/'application'/(fullname + '.py')
        if (filename != Path(ref['path']) or filename.resolve(strict=True) != filename
                or hashlib.sha256(filename.read_bytes()).hexdigest() != ref['sha256']):
            raise RuntimeError('Studio application overlay differs: ' + fullname)
        return importlib.util.spec_from_file_location(fullname, filename)

sys.meta_path.insert(0, _StudioOverlayFinder())
'''

LOAD_POLICY = '''
_studio_spec = importlib.util.spec_from_file_location('_studio_import_policy', U/'studio_import_policy.py')
if _studio_spec is None or _studio_spec.loader is None:raise RuntimeError('Studio policy loader unavailable')
_studio_policy = importlib.util.module_from_spec(_studio_spec)
sys.modules[_studio_spec.name] = _studio_policy
_studio_spec.loader.exec_module(_studio_policy)
_studio_policy.configure(_profile_cfg)
'''

INSTALL_CALLBACKS = '''
    from traffic_api.recording_import import RecordingImportStore
    import _studio_import_policy
    import_store = RecordingImportStore(W/'recording-imports', _studio_import_policy.ffprobe())
    imported_camera_id = _studio_import_policy.ensure_camera(sessions, context['camera_id'])
    imported_model = _studio_import_policy.ensure_imported_model(sessions)
    imported_callbacks = _studio_import_policy.build_callbacks(import_store, adapter, dict(os.environ))
'''


def transform_sources(base, project, successor, *, fast_recording=False, cuda_recording=False):
    def source(relative):
        return regular(base / relative).read_text(encoding='utf-8')

    output = {name: regular(base / name).read_bytes() for name in (
        'native_child_policy.py', 'live_child_policy.py', 'native_worker_entry.py',
        'live_worker_entry.py', 'private_bootstrap_live.py')}
    adapter = source('prototype_runtime_adapter.py')
    require(adapter.count(BASE_NAME) == 3, 'Private adapter runtime references changed')
    output['prototype_runtime_adapter.py'] = adapter.replace(BASE_NAME, successor.name).encode('utf-8')
    for name in ('private_bootstrap_api_live.py', 'private_bootstrap_decoder.py'):
        bootstrap = source(name)
        anchor = "(U/'evidence').mkdir(parents=True,exist_ok=True)"
        bootstrap = replace_once(bootstrap, anchor, LOAD_POLICY + anchor)
        if name == 'private_bootstrap_api_live.py':
            anchor = "for name in ['traffic_api','study_tools','study_classification','OTVision']:"
            bootstrap = replace_once(bootstrap, anchor, OVERLAY_HOOK + '\n' + anchor)
            bootstrap = replace_once(bootstrap,
                "if not Path(origin).resolve().is_relative_to(V):raise RuntimeError('Imported application module escaped: '+name)",
                "if not Path(origin).resolve().is_relative_to(V) and not _studio_policy.is_overlay(name, origin):raise RuntimeError('Imported application module escaped: '+name)")
            anchor = "        if kind=='vision':\n            expected=_native_policy.canonical_argv()"
            bootstrap = replace_once(bootstrap, anchor,
                "        if kind=='backend' and _studio_policy.admit_backend_child(executable, command, cwd, childenv):return\n" + anchor)
        else:
            if cuda_recording:
                anchor = "kind=os.environ['PROTOTYPE_ENV'];venv=V/('backend' if kind=='backend' else 'vision-openvino')/'.venv'"
                bootstrap = replace_once(bootstrap, anchor, anchor + "\n"
                    "_cuda_packages=_studio_policy.cuda_worker_packages(dict(os.environ), sys.argv)\n"
                    "if _cuda_packages is not None:venv=_cuda_packages.parents[1]")
                anchor = "packages=source/('backend' if kind=='backend' else 'vision-openvino')/'.venv/Lib/site-packages'"
                bootstrap = replace_once(bootstrap, anchor, anchor + "\n"
                    "if _cuda_packages is not None:packages=_cuda_packages")
                anchor = "sys.path[:0]=[str(V/'backend/src'),str(V),str(V/'vision'),str(V/'third_party/OTVision')]"
                bootstrap = replace_once(bootstrap, anchor, anchor + "\n"
                    "if _cuda_packages is not None:_studio_policy.verify_cuda_package_origins(_cuda_packages)")
            anchor = "        if kind=='vision':\n            expected=_native_policy.canonical_argv()"
            bootstrap = replace_once(bootstrap, anchor,
                "        if kind=='vision' and _studio_policy.admit_native_child(executable, command, cwd, childenv):return\n" + anchor)
            bootstrap = replace_once(bootstrap,
                "if not Path(origin).resolve().is_relative_to(V):raise RuntimeError('Imported application module escaped: '+name)",
                "if not Path(origin).resolve().is_relative_to(V) and not _studio_policy.is_worker_overlay(name, origin):raise RuntimeError('Imported application module escaped: '+name)")
        output[name] = bootstrap.encode('utf-8')

    launcher = source(LAUNCHER)
    launcher = replace_once(launcher,
        "        require(Path(sys.modules[module].__file__).resolve().is_relative_to(V), 'Application origin escaped private source')",
        "        module_path = Path(sys.modules[module].__file__).resolve()\n"
        "        overlay = cfg['studio_overlays'].get(module)\n"
        "        require(module_path.is_relative_to(V) or (overlay is not None and module_path == reference(overlay)), 'Application origin escaped private source')")
    anchor = '    sessions = sessionmaker(bind=engine, expire_on_commit=False)\n'
    launcher = replace_once(launcher, anchor, anchor + INSTALL_CALLBACKS)
    launcher = replace_once(launcher,
        'run_config=run_config, frame_validator=validator, analysis_slot=analysis_slot, **callbacks)',
        'run_config=run_config, frame_validator=validator, analysis_slot=analysis_slot,\n'
        "        recording_imports=import_store, imported_camera_id=imported_camera_id,\n"
        "        imported_cpu_profile=_studio_import_policy.imported_cpu_profile(),\n"
        "        imported_model=imported_model,\n"
        "        imported_analysis_profile=_studio_import_policy.imported_analysis_profile(),\n"
        + ("        import_execution_profile=_studio_import_policy.imported_execution_profile(),\n"
           if cuda_recording else '') +
        "        only_recording=cfg['studio_import_release'].get('only_recording'),\n"
        "        excluded_input_ids=cfg['studio_import_release'].get('excluded_input_ids', ()),\n"
        "        **imported_callbacks, **callbacks)")
    anchor = '    app = create_prototype_app(controller=controller, session_factory=sessions, project_root=V,\n'
    launcher = replace_once(launcher, anchor,
        "    live_module = sys.modules['traffic_api.live_run_controller']\n"
        "    require(Path(live_module.__file__).resolve() == reference(cfg['studio_overlays']['traffic_api.live_run_controller']),\n"
        "            'Live controller did not load its reviewed Studio overlay')\n" + anchor +
        "        recording_pilot_runner=_studio_import_policy.recording_pilot_runner(),\n")
    launcher = replace_once(launcher,
        "        live_result = controller_result.get('live', {})",
        "        live_result = controller_result.get('live', {})\n"
        "        report_result = getattr(app.state, 'recording_report_shutdown', {'worker_stopped': False})")
    launcher = replace_once(launcher,
        "                package_result.get('worker_stopped') is True),\n"
        "            'controller': controller_result, 'packages': package_result})",
        "                package_result.get('worker_stopped') is True and report_result.get('worker_stopped') is True),\n"
        "            'controller': controller_result, 'packages': package_result, 'recording_reports': report_result})")
    output[LAUNCHER] = launcher.encode('utf-8')

    decoder = regular(project/'vision/native_file_decoder.py').read_text(encoding='utf-8')
    decoder = replace_once(decoder, "        '-i', str(Path(source).resolve(strict=True)),",
        "        '-max_alloc', '67108864', '-f', 'mov', '-enable_drefs', '0', '-use_absolute_path', '0',\n"
        "        '-i', str(Path(source).resolve(strict=True)),")
    decoder = replace_once(decoder, 'env=os.environ.copy()', 'env=_decode_environment()')
    if fast_recording:
        decoder = fast_decoder_transport(decoder)
    decoder = replace_once(decoder, 'def build_ffmpeg_argv(',
        'from _studio_import_policy import decode_environment as _decode_environment\n\n\n'
        'def build_ffmpeg_argv(')
    output['studio_import_decoder.py'] = decoder.encode('utf-8')
    worker = source('native_worker_entry.py')
    worker = replace_once(worker, '        import worker\n        from native_file_decoder import NativeFileModule, build_ffmpeg_argv',
        '        from _studio_import_policy import worker_input, decode_argv, install_import_worker_overlays\n'
        '        approved = worker_input(sys.argv)\n'
        '        install_import_worker_overlays()\n'
        '        import worker\n'
        '        from studio_import_decoder import NativeFileModule, build_ffmpeg_argv')
    worker = replace_once(worker, "        source = Path(native['input']['path']).resolve(strict=True)",
        "        source = Path(approved['source'])")
    worker = replace_once(worker, "if native['argv'] != build_ffmpeg_argv(ffmpeg, source)",
        'if decode_argv(source) != build_ffmpeg_argv(ffmpeg, source)')
    worker = replace_once(worker, "source_sha256=native['input']['sha256']", "source_sha256=approved['input_sha256']")
    worker = replace_once(worker, '            av_module=decoder)',
        "            av_module=decoder, **({'tracker_profile': args.tracker_profile} "
        "if hasattr(args, 'tracker_profile') else {}))")
    if cuda_recording:
        worker = replace_once(worker, '"""Private file-only CPU entry, explicitly injecting the real native decoder."""',
                              '"""Private imported recording entry with the pinned native CPU decoder."""')
        anchor = "        if (args.input_file is None or args.source is not None or args.device != 'cpu'"
        worker = replace_once(worker, anchor,
            "        execution = approved['recording_execution_profile']\n"
            "        if (args.input_file is None or args.source is not None or args.device != execution['requested_device']\n"
            "                or args.engine != execution['runtime_backend']")
        worker = replace_once(worker, 'Native prototype entry requires offline CPU-only mode without classification/speed',
                              'Imported entry requires the pinned offline runtime without classification/speed')
    output['studio_import_worker.py'] = worker.encode('utf-8')
    output['studio_import_policy.py'] = POLICY.encode('utf-8')
    for module, relative in OVERLAYS.items():
        output[f'application/{module}.py'] = regular(REPO/relative).read_bytes()
    return output


def prepare(base, name, only_recording=None, start_with_recording=None, pilot_root=None, *,
            fast_recording=False, adaptive_recording=False, cuda_recording=False):
    require(not cuda_recording or (adaptive_recording and pilot_root is not None),
            'The CUDA recording profile requires --adaptive-recording and --recording-pilot')
    require(base.is_absolute() and base.name == BASE_NAME and base.resolve(strict=True) == base,
            'Supply the absolute canonical predecessor runtime')
    require(re.fullmatch(r'studio-imports-runtime-[a-z0-9][a-z0-9-]{0,47}', name),
            'Supply a new studio-imports-runtime-* version name')
    successor = base.parent/name
    require(not os.path.lexists(successor), 'Successor directory already exists')
    require(checksum(base/PROFILE) == BASE_SHA, 'Predecessor profile bytes changed')
    profile = json.loads((base/PROFILE).read_bytes())
    project = base.parent/'verify/project'
    require(Path(profile['private_root']) == base.parent and Path(profile['project_root']) == project,
            'Predecessor private roots differ')
    require(profile['ready_for_root_execution'] is True and profile['origin'] == 'http://127.0.0.1:18086',
            'Predecessor loopback runtime differs')
    bindings = ['fixture', 'process_environment', 'bootstrap', 'context', 'input_metadata',
                'adapter', 'frontend_manifest', 'decoder_launcher', 'native_worker_entry',
                'native_decoder_source', 'api_bootstrap', 'live_bootstrap', 'live_entry', 'live_policy',
                'live_worker', 'live_protocol', 'live_model', 'driver_admission', 'driver_launcher',
                'driver_overlay', 'driver_original_launcher', 'driver_original_bootstrap',
                'driver_original_contract', 'driver_wrapper', 'recorded_timeline']
    native = profile['native_decoder']
    ffprobe = Path(native['executable']['path']).with_name('ffprobe.exe')
    references = [profile[key] for key in bindings] + profile['source_bindings'] + profile['native_inputs']
    references += [native[key] for key in ('executable', 'input', 'policy')]
    references += json.loads(regular(Path(profile['frontend_manifest']['path'])).read_bytes())
    references += [{'path': str(ffprobe), 'sha256': PROBE_SHA}]
    require(not adaptive_recording or pilot_root is not None, 'The adaptive recording profile requires a local pilot')
    fast_sources = [{'path': str(project / relative), 'sha256': digest}
                    for relative, digest in FAST_RECORDING_BINDINGS.items()] if fast_recording else []
    references.extend(fast_sources)
    for ref in references:
        path = Path(ref['path'])
        require(path.is_absolute() and checksum(path) == ref['sha256'].lower(), f'Pinned input differs: {path}')
    output = transform_sources(base, project, successor, fast_recording=fast_recording or adaptive_recording,
                               cuda_recording=cuda_recording)
    worker_overlays = dict(ADAPTIVE_WORKER_OVERLAYS)
    if cuda_recording:
        worker_overlays['onnx_runtime'] = 'vision/onnx_runtime.py'
        output[CUDA_MANIFEST_FILE] = cuda_runtime_manifest(CUDA_PACKAGES)
    if adaptive_recording:
        weights = regular(REPO / ADAPTIVE_MODEL_SOURCE).read_bytes()
        require(sha256(weights).hexdigest() == ADAPTIVE_MODEL_SHA, 'Reviewed adaptive detector weights differ')
        output[ADAPTIVE_MODEL_FILE] = weights
        for module, relative in worker_overlays.items():
            output[f'recording-worker/{module}.py'] = regular(REPO / relative).read_bytes()
    if pilot_root is not None:
        require(pilot_root.is_absolute() and pilot_root.resolve(strict=True) == pilot_root,
                'Supply an absolute canonical local pilot directory')
        model, deps = pilot_root / 'model', pilot_root / 'deps'
        regular(model / 'model.safetensors')
        regular(deps / 'transformers/__init__.py')
        packages = REPO / 'vision-openvino/.venv/Lib/site-packages'
        regular(packages / 'torch/__init__.py')
        output['studio_recording_pilot.py'] = regular(REPO / 'scripts/studio_recording_pilot.py').read_bytes()
        source_hashes = {}
        pilot_sources = ('study_classification/__init__.py', 'study_classification/contracts.py',
                         'study_classification/visual_pilot.py', 'study_classification/visual_pilot_crops.py',
                         'study_classification/recording_visual_classification.py',
                         'dataset_tools/__init__.py', 'dataset_tools/paths.py', 'dataset_tools/validation.py')
        if adaptive_recording:
            pilot_sources += ('study_classification/automatic_vehicle_crops.py',
                              'study_classification/specialist_visual_pilot.py',
                              'study_classification/recording_observed_confidence.py')
        for relative in pilot_sources:
            data = regular(REPO / relative).read_bytes()
            output['pilot-source/' + relative] = data
            source_hashes[relative] = sha256(data).hexdigest()
        output['recording-pilot.json'] = emit_json({
            'model': str(model), 'deps': str(deps), 'vision_packages': str(packages), 'source': source_hashes,
            **({'policy': 'adaptive'} if adaptive_recording else {}),
        })
    relocated = {base/name: str(successor/name) for name in output if (base/name).is_file()}
    new_refs = {str(successor/name): {'path': str(successor/name), 'sha256': sha256(data).hexdigest()}
                for name, data in output.items()}

    def remap(value):
        if isinstance(value, dict):
            result = {key: remap(child) for key, child in value.items()}
            if 'sha256' in result and result.get('path') in new_refs:
                result['sha256'] = new_refs[result['path']]['sha256']
            return result
        if isinstance(value, list):
            return [remap(child) for child in value]
        if isinstance(value, str) and Path(value).is_absolute():
            return relocated.get(Path(value), value)
        return value

    profile = remap(profile)
    old_paths = {entry['path'] for entry in profile['source_bindings']}
    profile['source_bindings'].extend(ref for path, ref in new_refs.items() if path not in old_paths)
    profile['studio_overlays'] = {module: new_refs[str(successor/f'application/{module}.py')] for module in OVERLAYS}
    profile['studio_import_release'] = {'schema_version': 1, 'predecessor_profile_sha256': BASE_SHA,
        'probe': {'path': str(ffprobe), 'sha256': PROBE_SHA}, 'physical_autostart': False,
        'test_only': True, 'field_accepted': False}
    if fast_recording:
        profile['studio_import_release']['fast_recording'] = True
        profile['source_bindings'].extend(ref for ref in fast_sources if ref['path'] not in old_paths)
    if adaptive_recording:
        profile['studio_import_release']['adaptive_recording'] = {
            'model': new_refs[str(successor / ADAPTIVE_MODEL_FILE)],
            'worker_overlays': {module: new_refs[str(successor / f'recording-worker/{module}.py')]
                                for module in worker_overlays},
        }
    if cuda_recording:
        profile['studio_import_release']['cuda_recording'] = new_refs[str(successor / CUDA_MANIFEST_FILE)]
    if pilot_root is not None:
        profile['studio_import_release']['recording_pilot'] = {
            key: new_refs[str(successor / filename)]
            for key, filename in (('entry', 'studio_recording_pilot.py'), ('config', 'recording-pilot.json'))
        }
    if only_recording is not None:
        require(re.fullmatch(r'import-[0-9a-f]{32}', only_recording), 'Supply a canonical imported recording ID')
        regular(base.parent/'recording-imports'/only_recording/'manifest.json')
        profile['studio_import_release']['only_recording'] = only_recording
    if start_with_recording is not None:
        require(only_recording is None and re.fullmatch(r'import-[0-9a-f]{32}', start_with_recording),
                'Supply exactly one canonical initial recording ID')
        store = base.parent/'recording-imports'
        regular(store/start_with_recording/'manifest.json')
        # Exclude only inputs already present at setup. Future uploads enter the catalog normally.
        profile['studio_import_release']['excluded_input_ids'] = ['diagnostic-short', *sorted(
            path.name for path in store.iterdir()
            if path.name != start_with_recording and re.fullmatch(r'import-[0-9a-f]{32}', path.name))]
    # The old entrypoints retain their archived identities; these are new launchers.
    for action in ('start', 'stop'):
        launcher_name = f'lifecycle/{action.title()}StudioImports.cmd'
        command = (f'@echo off\r\nsetlocal\r\ncd /d "{project}"\r\nif errorlevel 1 exit /b %errorlevel%\r\n'
                   f'"{project/PYTHON}" -I -S "{successor/LAUNCHER}" {action} --contract "{successor/PROFILE}" '
                   '--root-execution-go\r\nexit /b %errorlevel%\r\n')
        output[launcher_name] = command.encode('ascii')
    for relative, data in output.items():
        if relative.endswith('.py'):
            compile(data, str(successor/relative), 'exec')
    output[PROFILE] = emit_json(profile)
    return successor, output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-runtime', type=Path, required=True)
    parser.add_argument('--runtime-name', required=True)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument('--only-recording', help='Expose only this registered recording in the Studio workspace')
    selection.add_argument('--start-with-recording', help='Begin with this recording while keeping new uploads enabled')
    parser.add_argument('--recording-pilot', type=Path, help='Local pinned TinyCLIP model and dependencies')
    parser.add_argument('--fast-recording', action='store_true',
                        help='Enable the faster ordered OpenVINO profile for imported files')
    parser.add_argument('--adaptive-recording', action='store_true',
                        help='Stage the pinned 1280 detector, repaired tracker and adaptive recording pilot')
    parser.add_argument('--cuda-recording', action='store_true',
                        help='Stage the guarded CUDA runtime for adaptive imported recordings')
    parser.add_argument('--validate-only', action='store_true')
    args = parser.parse_args()
    try:
        root, output = prepare(args.base_runtime, args.runtime_name, args.only_recording,
                               args.start_with_recording, args.recording_pilot, fast_recording=args.fast_recording,
                               adaptive_recording=args.adaptive_recording, cuda_recording=args.cuda_recording)
        if not args.validate_only:
            root.mkdir()
            for relative, data in output.items():
                target = root/relative
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open('xb') as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
        print(json.dumps({'state': 'validated' if args.validate_only else 'prepared', 'runtime': str(root),
                          'files': len(output), 'profile_sha256': sha256(output[PROFILE]).hexdigest()}))
    except (KeyError, OSError, ValueError, SyntaxError) as error:
        parser.exit(1, f'Studio assembly failed: {error}\n')


POLICY = r'''"""Exact imported-recording child and receipt policy, bound by the Studio profile."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import time
from uuid import UUID, uuid4, uuid5


U = Path(__file__).resolve().parent
W = U.parent
V = W/'verify/project'
STORE = W/'recording-imports'
MODEL = V/'models/weights/yolov8n.onnx'
MODEL_SHA = '2978db707f219624d58e58e72d9819d6fd205da7807d9959a852beaedbe95009'
ADAPTIVE_MODEL = U/'recording-worker/yolov8m-1280.onnx'
ADAPTIVE_MODEL_SHA = '7ee1f851e2320d5c77ae92794e9819665e17ebb4057098dd32bdd40d6bda9a57'
ADAPTIVE_MODEL_VERSION = 'studio-yolov8m-1280-onnx-fp32-v1'
ADAPTIVE_TRACKER_PROFILE = 'confirmed-relative-center'
CUDA_MODEL_VERSION = 'studio-yolov8m-1280-onnx-cuda-fp32-v1'
CUDA_PACKAGES = Path(@@CUDA_PACKAGES@@)
CUDA_MANIFEST = U/'recording-worker/cuda-runtime.json'
CUDA_MANIFEST_ENV = 'ALAIN_RECORDING_RUNTIME_MANIFEST_SHA256'
PYTHON = V/'.toolchain/python/cpython-3.12-windows-x86_64-none/python.exe'
PREFIX = [str(PYTHON), '-I', '-S', str(U/'private_bootstrap_decoder.py'), '--', str(U/'studio_import_worker.py')]
RECEIPT = 'PROTOTYPE_STUDIO_IMPORT_RECEIPT'
PROFILE_KEYS = ('PROTOTYPE_NATIVE_DECODER_PROFILE', 'PROTOTYPE_NATIVE_DECODER_PROFILE_SHA256')
MUTABLE_KEYS = ('TRACK_OUTBOX_PATH', 'ANALYSIS_PYTHON', 'ANALYSIS_WORKER', 'ANALYSIS_WEIGHTS',
                'YOLO_CONFIG_DIR', 'TORCH_HOME', 'MPLCONFIGDIR', 'XDG_CACHE_HOME', 'TEMP', 'TMP')
INPUT_ID = r'import-[0-9a-f]{32}'
SHA = r'[0-9a-f]{64}'
SYSTEM_KEYS = frozenset(('PATH', 'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'PATHEXT', 'SYSTEMDRIVE',
                         'NUMBER_OF_PROCESSORS', 'PROCESSOR_ARCHITECTURE', 'PROCESSOR_IDENTIFIER', 'OS'))
ORIGIN = '2000-01-01T00:00:00.000000Z'
MAX_BYTES = 5_000_000_000
_admitted_worker = None


def check(condition, message):
    if not condition:
        raise ValueError(message)


def owned(path, directory=False):
    for entry in (path, *path.parents):
        entry_stat = entry.lstat()
        check(not entry.is_symlink() and not getattr(entry_stat, 'st_file_attributes', 0) & 0x400,
              'Imported file or parent is a reparse point')
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    check(expected(path.stat().st_mode) and path.resolve(strict=True) == path, 'Canonical imported item required')
    return path


def digest(path):
    with owned(Path(path)).open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def configure(profile):
    global CFG
    CFG = profile
    check(CFG['studio_import_release']['schema_version'] == 1, 'Unsupported Studio policy')
    check(type(CFG['studio_import_release'].get('fast_recording', False)) is bool, 'Invalid recording CPU profile')
    imported_execution_profile()


def adaptive_recording():
    return CFG['studio_import_release'].get('adaptive_recording')


def imported_analysis_profile():
    if adaptive_recording() is None:
        return None
    return {'tracker_profile': ADAPTIVE_TRACKER_PROFILE, 'input_size': 1280, 'model_sha256': ADAPTIVE_MODEL_SHA,
            'tracker': {'algorithm': 'motion_v2', 'min_confidence': 0.27, 'min_hits': 3,
                        'max_lost_seconds': 1.5, 'confirmed_relative_center_limit': 0.75}}


def imported_execution_profile():
    release = CFG['studio_import_release']
    if 'cuda_recording' not in release:
        return None
    ref = release['cuda_recording']
    check(adaptive_recording() is not None and 'recording_pilot' in release
          and isinstance(ref, dict) and set(ref) == {'path', 'sha256'}
          and Path(ref['path']) == CUDA_MANIFEST and re.fullmatch(SHA, ref['sha256']),
          'Invalid imported CUDA runtime manifest binding')
    return {'runtime_backend': 'onnxruntime', 'requested_device': 'cuda',
            'execution_provider': 'CUDAExecutionProvider', 'device': 'cuda:0', 'use_tf32': 0,
            'runtime_manifest_sha256': ref['sha256']}


def cuda_worker_path(env):
    root = Path(env.get('SYSTEMROOT', ''))
    check(root.is_absolute() and root == Path(env.get('WINDIR', '')), 'Windows system root differs')
    return os.pathsep.join((str(root/'System32'), str(root)))


def cuda_worker_packages(env, argv):
    execution = imported_execution_profile()
    if execution is None or RECEIPT not in env:
        check(CUDA_MANIFEST_ENV not in env, 'CUDA manifest must belong to an exact imported worker')
        return None
    launch = load_receipt(env)
    check(argv == launch['argv'][3:] and Path.cwd() == V, 'Imported CUDA bootstrap command differs')
    check(digest(CUDA_MANIFEST) == execution['runtime_manifest_sha256'], 'CUDA runtime manifest changed')
    manifest = json.loads(CUDA_MANIFEST.read_bytes())
    check(manifest['schema_version'] == 1 and Path(manifest['site_packages']) == CUDA_PACKAGES,
          'Unexpected CUDA package directory')
    owned(CUDA_PACKAGES, directory=True)
    expected = manifest['entries']
    observed = set()
    for name in manifest['roots']:
        check(re.fullmatch(r'[A-Za-z0-9_.-]+', name) and name not in ('.', '..'), 'Invalid CUDA package root')
        root = owned(CUDA_PACKAGES/name, directory=True)
        for path in (root, *sorted(root.rglob('*'))):
            key = path.relative_to(CUDA_PACKAGES).as_posix()
            check(key in expected, 'Unpinned CUDA runtime entry: ' + key)
            if path.is_dir():
                check(expected[key] is None, 'CUDA runtime directory differs: ' + key)
                owned(path, directory=True)
            else:
                check(expected[key] == digest(path), 'Pinned CUDA runtime file differs: ' + key)
            observed.add(key)
    check(observed == set(expected), 'Pinned CUDA runtime entries are missing')
    return CUDA_PACKAGES


def verify_cuda_package_origins(packages):
    from importlib.util import find_spec
    import sys

    for name in ('onnxruntime', 'nvidia'):
        check(name not in sys.modules, 'CUDA package loaded before admission: ' + name)
        spec = find_spec(name)
        check(spec is not None and spec.origin == str(packages/name/'__init__.py'),
              'CUDA package import would escape the runtime manifest: ' + name)


def imported_model():
    profile = adaptive_recording()
    if profile is None:
        return MODEL, MODEL_SHA
    ref = profile['model']
    check(Path(ref['path']) == ADAPTIVE_MODEL and ref['sha256'] == ADAPTIVE_MODEL_SHA, 'Adaptive detector pin differs')
    return ADAPTIVE_MODEL, ADAPTIVE_MODEL_SHA


def is_worker_overlay(module, path):
    profile = adaptive_recording()
    ref = profile['worker_overlays'].get(module) if profile is not None else None
    return ref is not None and Path(path).resolve() == Path(ref['path'])


def install_import_worker_overlays():
    profile = adaptive_recording()
    if profile is None:
        return
    import importlib.util
    import sys

    class ImportWorkerFinder:
        def find_spec(self, fullname, path=None, target=None):
            ref = profile['worker_overlays'].get(fullname)
            if ref is None:
                return None
            source = U/'recording-worker'/(fullname + '.py')
            check(source == Path(ref['path']) and digest(source) == ref['sha256'], 'Pinned imported worker differs')
            return importlib.util.spec_from_file_location(fullname, source)

    check(not set(profile['worker_overlays']).intersection(sys.modules), 'Imported worker code was already loaded')
    sys.meta_path.insert(0, ImportWorkerFinder())


def ffprobe():
    ref = CFG['studio_import_release']['probe']
    path = Path(ref['path'])
    check(path == Path(CFG['native_decoder']['executable']['path']).with_name('ffprobe.exe')
          and digest(path) == ref['sha256'], 'Pinned FFprobe differs')
    return path


def is_overlay(module, path):
    ref = CFG['studio_overlays'].get(module)
    return ref is not None and Path(path).resolve() == Path(ref['path'])


def source_path(path, staging=False):
    path = Path(path)
    pattern = (r'\.staging-' if staging else '') + INPUT_ID
    check(path.is_absolute() and path.name == 'source.mp4' and path.parent.parent == STORE
          and re.fullmatch(pattern, path.parent.name), 'Exact managed import file required')
    owned(path)
    check(1 <= path.stat().st_size <= MAX_BYTES, 'Managed input is outside the size bound')
    return path


def canonical_uuid(value):
    check(isinstance(value, str) and str(UUID(value)) == value, 'Canonical identity required')
    return value


def probe_argv(executable, path):
    return [str(executable), '-v', 'error', '-max_alloc', '67108864', '-protocol_whitelist', 'file,pipe',
            '-f', 'mov', '-enable_drefs', '0', '-select_streams', 'v:0', '-show_entries',
            'format=duration:stream=codec_name,width,height,time_base,start_pts:stream_side_data=rotation',
            '-of', 'json', str(path)]


def decode_argv(path):
    argv = list(CFG['native_decoder']['argv'])
    position = argv.index('-i')
    argv[position + 1] = str(path)
    argv[position:position] = ['-max_alloc', '67108864', '-f', 'mov', '-enable_drefs', '0', '-use_absolute_path', '0']
    return argv


def imported_cpu_profile():
    if adaptive_recording() is not None:
        return (6, 1280, 1)
    return (4, 640, 3) if CFG['studio_import_release'].get('fast_recording') else (6, 640, 1)


def worker_argv(path, session_id):
    threads, input_size, requests = imported_cpu_profile()
    weight_path, _ = imported_model()
    profile = imported_analysis_profile()
    execution = imported_execution_profile()
    device, engine = ('cuda', 'onnxruntime') if execution is not None else ('cpu', 'openvino')
    cpu_core_type = 'any' if execution is not None else 'performance'
    maximum_rate = 90 if requests == 3 or profile is not None else 30
    argv = [*PREFIX, '--input-file', str(path), '--device', device, '--engine', engine,
            '--weights', str(weight_path), '--session-id', canonical_uuid(session_id),
            '--offline-origin', ORIGIN, '--offline-origin-kind', 'test', '--tracker', 'motion',
            '--input-size', str(input_size), '--cpu-threads', str(threads), '--cpu-core-type', cpu_core_type,
            '--opencv-threads', '1', '--pipelined-output', '--inference-requests', str(requests),
            '--max-fps', str(maximum_rate)]
    if profile is not None:
        argv.extend(('--tracker-profile', profile['tracker_profile']))
    return argv


def matches(command, argv):
    if isinstance(command, str):
        return command == subprocess.list2cmdline(argv)
    return isinstance(command, (list, tuple)) and list(command) == argv


def env_digest(env):
    return hashlib.sha256(json.dumps(dict(env), sort_keys=True, separators=(',', ':'),
        ensure_ascii=False, allow_nan=False).encode('utf-8')).hexdigest()


def load_receipt(env):
    path = Path(env[RECEIPT])
    check(path.parent == W/'integration' and path.name.endswith('-import-launch.json')
          and owned(path).stat().st_size <= 16384, 'Exact bounded import receipt required')
    launch = json.loads(path.read_bytes())
    execution = imported_execution_profile()
    check(path.name == canonical_uuid(launch['run_id']) + '-import-launch.json'
          and launch['schema_version'] == 1 and launch['test_only'] is True
          and launch['field_accepted'] is False and launch['environment_sha256'] == env_digest(env)
          and env.get('PROTOTYPE_WORKER_LAUNCH_RECEIPT') == str(path)
          and env.get('PROTOTYPE_ENV') == 'vision'
          and launch['cwd'] == str(V), 'Imported worker receipt or environment differs')
    if execution is None:
        check(env.get('CUDA_VISIBLE_DEVICES') == '' and CUDA_MANIFEST_ENV not in env
              and 'recording_execution_profile' not in launch, 'CPU recording worker environment differs')
    else:
        check(env.get('CUDA_VISIBLE_DEVICES') == '0' and env.get('PATH') == cuda_worker_path(env)
              and env.get(CUDA_MANIFEST_ENV) == execution['runtime_manifest_sha256']
              and launch.get('recording_execution_profile') == execution
              and re.fullmatch(SHA, launch.get('config_sha256', '')),
              'CUDA recording worker launch pin differs')
    path = source_path(launch['source'])
    _, model_sha = imported_model()
    check(path.parent.name == launch['input_id'] and re.fullmatch(SHA, launch['input_sha256'])
          and path.stat().st_size == launch['bytes'] and launch['model_sha256'] == model_sha
          and launch['argv'] == worker_argv(path, launch['session_id']), 'Imported receipt binding differs')
    return launch


def admit_backend_child(executable, command, cwd, env):
    if isinstance(env, dict) and 'STUDIO_RECORDING_PILOT_REQUEST' in env:
        run_id, projection_id, request_id = env['STUDIO_RECORDING_PILOT_REQUEST'].split(':')
        argv, request = pilot_command(run_id, projection_id, request_id)
        check((executable is None or Path(executable) == PYTHON) and Path(cwd) == V
              and matches(command, argv) and env == pilot_environment(run_id, projection_id, request_id)
              and owned(request).stat().st_size <= 16 * 1024 * 1024,
              'Recording pilot child command differs')
        return True
    probe = Path(CFG['studio_import_release']['probe']['path'])
    probe_prefix = subprocess.list2cmdline([str(probe)]) + ' '
    if isinstance(command, str) and command.startswith(probe_prefix):
        check((executable is None or Path(executable) == probe) and cwd is None and env is None
              and 'FFREPORT' not in os.environ, 'FFprobe must inherit the guarded environment')
        # Only the staging UUID varies. Compare the resulting Windows command in full.
        ids = re.findall(r'\.staging-(import-[0-9a-f]{32})', command)
        check(len(ids) == 1, 'Exact FFprobe stage name required')
        path = source_path(STORE/f'.staging-{ids[0]}'/'source.mp4', staging=True)
        check(matches(command, probe_argv(ffprobe(), path)), 'FFprobe command differs')
        return True
    if not isinstance(env, dict) or RECEIPT not in env:
        return False
    launch = load_receipt(env)
    check((executable is None or Path(executable) == PYTHON) and Path(cwd) == V
          and matches(command, launch['argv']) and all(env.get(key) == os.environ.get(key)
              for key in (*PROFILE_KEYS, *MUTABLE_KEYS)), 'Imported worker command differs')
    if imported_execution_profile() is not None:
        expected = worker_environment(os.environ, SYSTEM_KEYS)
        expected.update(PROTOTYPE_WORKER_LAUNCH_RECEIPT=env[RECEIPT], **{RECEIPT: env[RECEIPT]})
        check(env == expected, 'Exact CUDA recording worker environment required')
    return True


def pilot_command(run_id, projection_id, request_id):
    canonical_uuid(run_id)
    canonical_uuid(request_id)
    check(re.fullmatch(SHA, projection_id), 'Canonical pilot projection required')
    profile = CFG['studio_import_release']['recording_pilot']
    entry = U/'studio_recording_pilot.py'
    config = U/'recording-pilot.json'
    for path, ref in ((entry, profile['entry']), (config, profile['config'])):
        check(path == Path(ref['path']) and digest(path) == ref['sha256'], 'Pinned recording pilot code differs')
    directory = W/'runs'/run_id
    owned(directory, directory=True)
    request = directory/('.pilot-request-' + request_id + '.json')
    return [str(PYTHON), '-B', '-I', '-S', str(entry), run_id, projection_id, request_id], request


def pilot_environment(run_id, projection_id, request_id):
    keys = ('SYSTEMROOT', 'WINDIR', 'SYSTEMDRIVE', 'PATH')
    env = {key: os.environ[key] for key in keys if key in os.environ}
    scratch = str(W/'runs'/run_id/('.pilot-work-' + request_id))
    env.update(STUDIO_RECORDING_PILOT_REQUEST=':'.join((run_id, projection_id, request_id)),
               TEMP=scratch, TMP=scratch, HF_HOME=scratch,
               HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1', HF_HUB_DISABLE_TELEMETRY='1',
               PYTHONUTF8='1', PYTHONIOENCODING='utf-8', CUDA_VISIBLE_DEVICES='')
    return env


def recording_pilot_timeout_seconds():
    # The scorer processes eligible crops after the detector finishes. Its
    # wall-clock limit is independent of source duration and track eligibility.
    return 90 * 60 if imported_execution_profile() is not None else 30 * 60


def recording_pilot_runner():
    if 'recording_pilot' not in CFG['studio_import_release']:
        return None

    def run(run_directory, trajectory, facts, cancelled):
        run_id, projection_id, request_id = run_directory.name, trajectory.stem, str(uuid4())
        expected = V/'data/recording-reports'/run_id/'trajectory-cache'/(projection_id + '.ndjson')
        check(run_directory == W/'runs'/run_id and trajectory == expected, 'Recording pilot path differs')
        owned(trajectory)
        argv, request = pilot_command(run_id, projection_id, request_id)
        scratch = run_directory/('.pilot-work-' + request_id)
        scratch.mkdir()
        try:
            with request.open('x', encoding='utf-8') as stream:
                json.dump(facts, stream, allow_nan=False, separators=(',', ':'))
            with (run_directory/'recording-pilot.log').open('a', encoding='utf-8') as log:
                env = pilot_environment(run_id, projection_id, request_id)
                with subprocess.Popen(argv, cwd=V, env=env, stdout=log, stderr=log,
                                      creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as child:
                    try:
                        deadline = time.monotonic() + recording_pilot_timeout_seconds()
                        while child.poll() is None and not cancelled() and time.monotonic() < deadline:
                            try:
                                child.wait(timeout=0.5)
                            except subprocess.TimeoutExpired:
                                continue
                        check(child.poll() == 0, 'Recording pilot worker did not publish a result')
                    finally:
                        if child.poll() is None:
                            child.kill()
                            child.wait(timeout=10)
        finally:
            request.unlink(missing_ok=True)
            shutil.rmtree(owned(scratch, directory=True))

    return run


def worker_input(argv):
    global _admitted_worker
    check(_admitted_worker is None, 'Imported worker already authenticated')
    launch = load_receipt(os.environ)
    weight_path, model_sha = imported_model()
    check(argv == launch['argv'][5:] and Path.cwd() == V
          and digest(launch['source']) == launch['input_sha256'] and digest(weight_path) == model_sha,
          'Imported worker input/model changed')
    # OpenCV augments PATH during import. Preserve the fully verified environment
    # for the native process instead of inheriting subsequent runtime changes.
    _admitted_worker = (launch, dict(os.environ))
    return launch


def decode_environment():
    check(_admitted_worker is not None, 'Imported worker admission required before decode')
    env = dict(_admitted_worker[1])
    if imported_execution_profile() is not None:
        env['CUDA_VISIBLE_DEVICES'] = ''
        for key in (CUDA_MANIFEST_ENV, RECEIPT, 'PROTOTYPE_WORKER_LAUNCH_RECEIPT'):
            env.pop(key)
    return env


def admit_native_child(executable, command, cwd, env):
    if RECEIPT not in os.environ:
        return False
    expected_env = decode_environment()
    launch = load_receipt(_admitted_worker[1])
    ref = CFG['native_decoder']['executable']
    ffmpeg = Path(ref['path'])
    check(launch == _admitted_worker[0] and (executable is None or Path(executable) == ffmpeg)
          and Path(cwd) == V and env == expected_env and 'FFREPORT' not in env and digest(ffmpeg) == ref['sha256']
          and matches(command, decode_argv(launch['source'])), 'Imported native CPU decoder command differs')
    return True


def ensure_camera(session_factory, original_camera_id):
    from sqlalchemy.dialects.postgresql import insert
    from traffic_api.models import Camera

    with session_factory.begin() as session:
        original = session.get(Camera, UUID(original_camera_id))
        check(original is not None, 'Trusted study camera missing')
        camera_id = uuid5(original.site_id, 'alain-offline-recording-imports-v1')
        identity = dict(site_id=original.site_id, name='Imported recordings', media_path='offline-recording-imports',
                        is_enabled=False, is_active=False, credential_ref=None)
        session.execute(insert(Camera).values(id=camera_id, **identity).on_conflict_do_nothing(index_elements=['id']))
        camera = session.get(Camera, camera_id)
        check(camera is not None and all(getattr(camera, key) == value for key, value in identity.items()),
              'Imported recording camera identity differs')
    return str(camera_id)


def ensure_imported_model(session_factory):
    if adaptive_recording() is None:
        return None
    from sqlalchemy.dialects.postgresql import insert
    from traffic_api.models import ModelVersion

    weights, model_sha = imported_model()
    check(digest(weights) == model_sha, 'Adaptive detector differs from reviewed local weights')
    execution = imported_execution_profile()
    namespace = UUID('c92d36e5-fc1f-4728-814c-7e8072106871')
    version = CUDA_MODEL_VERSION if execution is not None else ADAPTIVE_MODEL_VERSION
    model_id = uuid5(namespace, f'{version}:{model_sha}' if execution is not None else model_sha)
    settings = {'runtime': 'openvino', 'device': 'cpu', 'format': 'onnx', 'input_size': 1280}
    if execution is not None:
        settings.update(runtime='onnxruntime', device='cuda', execution_provider='CUDAExecutionProvider', use_tf32=0)
    identity = {'version': version, 'weights_ref': 'models/weights/candidates/yolov8m-1280.onnx',
                'weights_sha256': model_sha, 'license_id': 'AGPL-3.0',
                'settings': settings}
    with session_factory.begin() as session:
        session.execute(insert(ModelVersion).values(id=model_id, **identity).on_conflict_do_nothing())
        model = session.get(ModelVersion, model_id)
        check(model is not None and all(getattr(model, key) == value for key, value in identity.items()),
              'Adaptive detector model registration differs')
    return str(model_id), weights, model_sha


def worker_environment(parent_environment, system_keys):
    environment = {key: value for key, value in parent_environment.items() if key.upper() in system_keys}
    environment.update({key: parent_environment[key] for key in (*PROFILE_KEYS, *MUTABLE_KEYS)})
    home = W/'integration/worker-home'
    environment.update(PROTOTYPE_ENV='vision', PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1',
        PYTHONIOENCODING='utf-8', CUDA_VISIBLE_DEVICES='', USERPROFILE=str(home),
        APPDATA=str(home/'AppData/Roaming'), LOCALAPPDATA=str(home/'AppData/Local'))
    execution = imported_execution_profile()
    if execution is not None:
        environment.update(PATH=cuda_worker_path(environment), CUDA_VISIBLE_DEVICES='0',
                           **{CUDA_MANIFEST_ENV: execution['runtime_manifest_sha256']})
    return environment


def build_callbacks(store, adapter, parent_environment):
    from traffic_api.prototype_run_controller import WorkerCommand

    integration = W/'integration'
    owned(integration, directory=True)
    home = integration/'worker-home'
    for directory in (home, home/'AppData/Roaming', home/'AppData/Local'):
        owned(directory, directory=True)
    environment = worker_environment(parent_environment, adapter.SYSTEM_KEYS)
    execution = imported_execution_profile()
    weights, model_sha = imported_model()

    def approved(item):
        imported = store.get(item.input_id)
        check(imported is not None and imported.path == item.path and imported.input_sha256 == item.input_sha256
              and item.model_path == weights and item.model_sha256 == model_sha and item.origin_kind == 'test'
              and adapter._origin(item.origin) == ORIGIN and item.frame_limit is None,
              'Exact registered TEST_ONLY imported input required')
        source_path(imported.path)
        return imported

    def command_factory(spec):
        imported = approved(spec.input)
        check((spec.config.cpu_threads, spec.config.input_size, spec.config.inference_requests) == imported_cpu_profile(),
              'Unsupported imported CPU configuration')
        check(getattr(spec.config, 'recording_execution_profile', None) == execution,
              'Unsupported imported recording execution configuration')
        receipt = integration/(canonical_uuid(spec.run_id) + '-import-launch.json')
        env = dict(environment, PROTOTYPE_WORKER_LAUNCH_RECEIPT=str(receipt), **{RECEIPT: str(receipt)})
        argv = worker_argv(imported.path, spec.session_id)
        record = {'schema_version': 1, 'run_id': spec.run_id, 'session_id': spec.session_id, 'argv': argv,
            'windows_command_line': subprocess.list2cmdline(argv), 'cwd': str(V), 'env_kind': 'vision',
            'source': str(imported.path), 'input_id': imported.input_id, 'bytes': imported.size_bytes,
            'input_sha256': imported.input_sha256, 'model_sha256': model_sha,
            'config_sha256': spec.config.config_sha256, 'environment_sha256': env_digest(env),
            'test_only': True, 'field_accepted': False}
        if execution is not None:
            record['recording_execution_profile'] = execution
        adapter._exclusive_json(receipt, record)
        return WorkerCommand(tuple(argv), V, env, receipt)

    def validate_command(command, spec=None):
        launch = load_receipt(command.env)
        check(command.launch_receipt == Path(command.env[RECEIPT]) and command.cwd == V
              and tuple(launch['argv']) == tuple(command.argv), 'Imported CPU worker receipt differs')
        if spec is not None:
            item = approved(spec.input)
            check(launch['run_id'] == spec.run_id and launch['session_id'] == spec.session_id
                  and launch['input_sha256'] == item.input_sha256 and launch['input_id'] == item.input_id
                  and launch['config_sha256'] == spec.config.config_sha256
                  and getattr(spec.config, 'recording_execution_profile', None) == execution,
                  'Imported worker scope differs')

    def retention_adapter(item, run_id, private_run_dir):
        imported = approved(item)
        directory = owned(Path(private_run_dir), directory=True)
        check(directory == W/'runs'/canonical_uuid(run_id), 'Exact managed retention directory required')
        destination = directory/'retained-input.mp4'
        content = hashlib.sha256()
        size = 0
        with imported.path.open('rb') as source, destination.open('xb') as target:
            for block in iter(lambda: source.read(1024 * 1024), b''):
                size += len(block)
                check(size <= imported.size_bytes and target.write(block) == len(block), 'Copy size differs')
                content.update(block)
            target.flush()
            os.fsync(target.fileno())
        check(size == imported.size_bytes and content.hexdigest() == imported.input_sha256
              and digest(destination) == imported.input_sha256, 'Retained imported recording changed')
        duration = imported.duration_seconds
        basis = 'measured_metadata' if duration is not None else 'unknown'
        manifest = {'schema_version': 1, 'run_id': run_id, 'mode': 'retained_input_copy',
            'input_id': imported.input_id, 'input_sha256': imported.input_sha256, 'retained_file': destination.name,
            'bytes': size, 'duration_seconds': duration, 'duration_basis': basis, 'origin': ORIGIN,
            'origin_kind': 'test', 'metadata': {'state': 'managed_import', 'metadata_sha256': imported.metadata_sha256},
            'test_only': True, 'field_accepted': False}
        manifest_sha = adapter._exclusive_json(directory/'retention-manifest.json', manifest)
        return {'mode': 'retained_input_copy', 'sha256': imported.input_sha256, 'bytes': size,
                'duration_seconds': duration, 'duration_basis': basis, 'manifest_sha256': manifest_sha}

    return {'imported_command_factory': command_factory, 'imported_command_validator': validate_command,
            'imported_executor': adapter._OwnedExecutor(validate_command, integration),
            'imported_retention_adapter': retention_adapter}
'''.replace('@@CUDA_PACKAGES@@', repr(str(CUDA_PACKAGES)))


if __name__ == '__main__':
    main()
