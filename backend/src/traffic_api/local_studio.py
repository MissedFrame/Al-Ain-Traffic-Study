"""Loopback Review Studio for a source checkout with a fresh private database."""

from hashlib import file_digest
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
from uuid import NAMESPACE_URL, uuid4, uuid5

from sqlalchemy import create_engine, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import URL
from sqlalchemy.orm import sessionmaker

from traffic_api.analysis import AnalysisSupervisor
from traffic_api.recording_storage import retain_video
from traffic_api.live_frame_protocol import AnalysisSlot
from traffic_api.live_run_controller import LiveRunController
from traffic_api.local_postgres import managed_postgres
from traffic_api.models import Camera, ModelVersion, Site
from traffic_api.process_job import ProcessJob
from traffic_api.prototype_app import create_prototype_app
from traffic_api.prototype_run_controller import (
    PrototypeRunController, PrototypeRunError, RunConfig, WorkerCommand,
    _atomic, _stamp, run_config_sha256,
)
from traffic_api.python_runtime import environment_python, python_command
from traffic_api.recording_import import RecordingImportStore
from traffic_api.remote_worker import RemoteWorker, _worker_environment


STUDIO_ROOT = Path('data/studio')
DATABASE_CONFIG = STUDIO_ROOT / 'database.json'
DB_PORT = 55437
DB_NAME = 'prototype_demo'
DB_ROLE = 'prototype_owner'
SITE = uuid5(NAMESPACE_URL, 'al-ain-local-review-studio')
IMPORT_CAMERA = uuid5(SITE, 'recording-imports')
LOCAL_MODEL_MANIFEST = Path('.toolchain/yolov8m-1280-local.json')
CUDA_RUNTIME_MANIFEST = Path('.toolchain/studio-cuda-runtime.json')
UVH26_RUNTIME_MANIFEST = Path('.toolchain/studio-uvh26-runtime.json')
RECORDING_CLASSIFIER_SETTING = 'ALAIN_RECORDING_CLASSIFIER'


def digest(path):
    with path.open('rb') as source:
        return file_digest(source, 'sha256').hexdigest()


def prepare_cuda_manifest(root):
    assembler = runpy.run_path(str(root / 'scripts/assemble-studio-imports.py'))
    return assembler['cuda_runtime_manifest'](root / 'vision-gpu/.venv/Lib/site-packages')


def adaptive_model(root):
    local = root / LOCAL_MODEL_MANIFEST
    if not local.is_file():
        return None
    published = json.loads((root / 'models/model-manifest-yolov8m-1280.json').read_text(encoding='utf-8'))
    receipt = json.loads(local.read_text(encoding='utf-8'))
    source = root / published['weights']['file']
    weights = root / published['onnx_export']['file']
    exported = receipt['onnx_export']
    if (receipt['weights'] != published['weights'] or digest(source) != published['weights']['sha256']
            or exported['file'] != published['onnx_export']['file'] or exported['input_shape'] != [1, 3, 1280, 1280]
            or exported['precision'] != 'FP32' or digest(weights) != exported['sha256']):
        raise RuntimeError('Review Studio YOLOv8m export differs from its verified local provenance')
    return weights, exported['sha256']


def database_url(password):
    return URL.create('postgresql+psycopg', username=DB_ROLE, password=password,
                      host='127.0.0.1', port=DB_PORT, database=DB_NAME)


def verify_database(connection, private):
    data, port, name, role = connection.execute(text(
        "SELECT current_setting('data_directory'), current_setting('port'), current_database(), current_user"
    )).one()
    if (Path(data).resolve(), port, name, role) != (private / 'postgres', str(DB_PORT), DB_NAME, DB_ROLE):
        raise RuntimeError('Review Studio database identity differs from this checkout')


def studio_database(root):
    private = root / STUDIO_ROOT
    return managed_postgres(root, private / 'postgres', DB_PORT, private / 'postgres.log')


def uvh26_runtime(root):
    from study_classification.uvh26_detector import ASSETS, ASSET_DIRECTORY, SOURCE_ARCHIVE

    asset_dir = root / ASSET_DIRECTORY
    venv = asset_dir / '.venv'
    interpreter = environment_python(venv)
    try:
        receipt = json.loads((root / UVH26_RUNTIME_MANIFEST).read_bytes())
    except (FileNotFoundError, ValueError) as error:
        raise RuntimeError('Set up local Review Studio to provision the UVH-26 classifier') from error
    if (type(receipt) is not dict or receipt.keys() != {'schema_version', 'device'}
            or type(receipt['schema_version']) is not int or receipt['schema_version'] != 1
            or receipt['device'] not in ('cuda', 'cpu')):
        raise RuntimeError('UVH-26 runtime receipt is invalid. Set up local Review Studio again.')
    required = (interpreter, venv / 'pyvenv.cfg', asset_dir / SOURCE_ARCHIVE,
                *(asset_dir / filename for filename in ASSETS))
    if not all(path.is_file() for path in required):
        raise RuntimeError('UVH-26 runtime is incomplete. Set up local Review Studio again.')
    return interpreter, receipt['device']


def zero_shot_runtime(root):
    from scripts.studio_recording_pilot import ZERO_SHOT_RUNTIME, ZERO_SHOT_RUNTIME_MANIFEST
    from study_classification.zero_shot_scorer import SIGLIP2

    venv = root / ZERO_SHOT_RUNTIME
    interpreter = environment_python(venv)
    try:
        receipt = json.loads((root / ZERO_SHOT_RUNTIME_MANIFEST).read_bytes())
    except (FileNotFoundError, ValueError) as error:
        raise RuntimeError('Run scripts/setup-crop-classifiers.py to provision the zero-shot classifier') from error
    if (type(receipt) is not dict or receipt.keys() != {'schema_version', 'device'}
            or type(receipt['schema_version']) is not int or receipt['schema_version'] != 1
            or receipt['device'] not in ('cuda', 'cpu')):
        raise RuntimeError('Zero-shot runtime receipt is invalid. Run scripts/setup-crop-classifiers.py again.')
    required = (interpreter, venv / 'pyvenv.cfg', *(SIGLIP2.directory(root) / filename for filename in SIGLIP2.files))
    if not all(path.is_file() for path in required):
        raise RuntimeError('Zero-shot runtime is incomplete. Run scripts/setup-crop-classifiers.py again.')
    return interpreter, receipt['device']


def recording_classification_policy(root, environment):
    """Return the classifier that newly imported recordings are sealed with: UVH-26 unless the setting opts in."""
    from scripts.studio_recording_pilot import DEFAULT_UVH26_POLICY, ZERO_SHOT_POLICIES

    choice = environment.get(RECORDING_CLASSIFIER_SETTING, DEFAULT_UVH26_POLICY)
    if choice not in (DEFAULT_UVH26_POLICY, *ZERO_SHOT_POLICIES):
        raise RuntimeError(f'{RECORDING_CLASSIFIER_SETTING} must be {DEFAULT_UVH26_POLICY}, '
                           + ' or '.join(ZERO_SHOT_POLICIES))
    if choice in ZERO_SHOT_POLICIES:
        zero_shot_runtime(root)
    return choice


def _run_classification_child(argv, root, env, log_path, cancelled):
    with log_path.open('a', encoding='utf-8') as log:
        with subprocess.Popen(argv, cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=log,
                              stderr=log, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as child:
            try:
                job = ProcessJob(child)
            except BaseException:
                child.kill()
                raise
            try:
                while True:
                    if cancelled and cancelled():
                        child.terminate()
                        return
                    try:
                        result = child.wait(timeout=.5)
                    except subprocess.TimeoutExpired:
                        continue
                    if result != 0:
                        raise RuntimeError(f'Local recording classification failed. See {log_path.name}.')
                    return
            finally:
                job.close()


def shadow_runner(root, environment):
    def run(run_id, destination, cancelled):
        interpreter, device = uvh26_runtime(root)
        env = environment | {'CUDA_VISIBLE_DEVICES': '0' if device == 'cuda' else '', 'PYTHONDONTWRITEBYTECODE': '1',
                             'HF_HUB_OFFLINE': '1', 'TRANSFORMERS_OFFLINE': '1'}
        argv = python_command(interpreter, [str(root / 'scripts/benchmark-uvh26.py'), '--shadow', '--measure-production',
                               '--run-id', run_id, '--device', device, '--output-dir', str(destination)])
        destination.parent.mkdir(parents=True, exist_ok=True)
        _run_classification_child(argv, root, env, destination.with_suffix('.log'), cancelled)
    return run


def pilot_runner(root, python, worker_env):
    from scripts.studio_recording_pilot import DEFAULT_UVH26_POLICY, UVH26_POLICIES, ZERO_SHOT_POLICIES, recording_policy

    private = root / STUDIO_ROOT
    temporary = private / 'tmp'
    temporary.mkdir(exist_ok=True)
    offline_env = worker_env | {'TMP': str(temporary), 'TEMP': str(temporary), 'HF_HUB_OFFLINE': '1',
                                'TRANSFORMERS_OFFLINE': '1', 'HF_HOME': str(private / 'huggingface'),
                                'HF_HUB_DISABLE_TELEMETRY': '1'}

    def run(run_directory, trajectory, facts, cancelled):
        policy = recording_policy(run_directory, DEFAULT_UVH26_POLICY, zero_shot=True)
        device = None
        if policy in UVH26_POLICIES:
            interpreter, device = uvh26_runtime(root)
            env = offline_env | {'ALAIN_UVH26_DEVICE': device}
        elif policy in ZERO_SHOT_POLICIES:
            interpreter, device = zero_shot_runtime(root)
            env = offline_env | {'ALAIN_ZERO_SHOT_DEVICE': device}
        else:
            if not ((private / 'tinyclip/model.safetensors').is_file() and
                    (root / '.toolchain/studio-pilot/transformers/__init__.py').is_file()):
                return
            interpreter, env = python, offline_env
        request_id = str(uuid4())
        request = run_directory / f'.pilot-request-{request_id}.json'
        argv = python_command(interpreter, [str(root / 'scripts/studio_recording_pilot.py'), '--source-checkout',
                                           run_directory.name, trajectory.stem, request_id])
        _atomic(request, facts)
        try:
            from study_classification.live_uvh_lock import gpu_reservation
            from contextlib import nullcontext
            with gpu_reservation(root) if device == 'cuda' else nullcontext():
                _run_classification_child(argv, root, env, run_directory / 'recording-pilot.log', cancelled)
        finally:
            request.unlink(missing_ok=True)
    return run


class RecordingExecutor:
    def __init__(self):
        self.job = None

    def spawn(self, command):
        child = subprocess.Popen(command.argv, cwd=command.cwd, env=command.env,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 encoding='utf-8', errors='replace',
                                 creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        try:
            self.job = ProcessJob(child)
        except BaseException:
            child.kill()
            child.communicate()
            raise
        return child

    def request_stop(self, child):
        child.terminate()

    def wait(self, child, timeout_seconds):
        try:
            result = child.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            return None
        if self.job is not None:
            self.job.close()
            self.job = None
        return result

    def kill(self, child):
        child.kill()


def create_local_studio(root):
    private = (root / STUDIO_ROOT).resolve()
    if private != root / STUDIO_ROOT:
        raise RuntimeError('Review Studio requires a private directory inside this checkout')
    config = json.loads((root / DATABASE_CONFIG).read_text(encoding='utf-8-sig'))
    engine = create_engine(database_url(config['password']), pool_pre_ping=True,
                           connect_args={'connect_timeout': 3})
    with engine.connect() as connection:
        verify_database(connection, private)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)

    adaptive = adaptive_model(root)
    execution = None
    cuda_manifest = root / CUDA_RUNTIME_MANIFEST
    if adaptive is not None and cuda_manifest.is_file():
        if cuda_manifest.read_bytes() != prepare_cuda_manifest(root):
            raise RuntimeError('Review Studio CUDA packages differ from the prepared runtime')
        execution = {'runtime_backend': 'onnxruntime', 'requested_device': 'cuda',
                     'execution_provider': 'CUDAExecutionProvider', 'device': 'cuda:0',
                     'use_tf32': 0, 'runtime_manifest_sha256': digest(cuda_manifest)}
    engine_name, device = ('onnxruntime', 'cuda') if execution else ('openvino', 'cpu')

    def register_model(source, model_hash, name, input_size, *, execution_profile=None):
        weights = private / f'{name}-{model_hash}.onnx'
        if not weights.exists():
            temporary = weights.with_suffix('.download')
            shutil.copyfile(source, temporary)
            temporary.replace(weights)
        if digest(weights) != model_hash:
            raise RuntimeError('The private Review Studio model differs from its verified export')
        model_id = uuid5(SITE, f'{model_hash}:cuda' if execution_profile else model_hash)
        fields = dict(id=model_id, version=f'local-{model_hash}' + ('-cuda' if execution_profile else ''),
                      weights_ref=weights.name, weights_sha256=model_hash, license_id='AGPL-3.0',
                      settings={'runtime': 'onnxruntime' if execution_profile else 'openvino',
                                'device': 'cuda' if execution_profile else 'cpu', 'input_size': input_size})
        return (model_id, weights, model_hash), fields

    source_weights = root / 'models/weights/yolov8n.onnx'
    live_model, live_fields = register_model(source_weights, digest(source_weights), 'yolov8n', 640)
    recording_model, recording_fields = (register_model(*adaptive, 'yolov8m-1280', 1280,
                                                         execution_profile=execution)
                                         if adaptive is not None else (live_model, live_fields))
    with sessions.begin() as session:
        for entity, fields in (
            (Site, dict(id=SITE, name='Local Review Studio', timezone_name='UTC')),
            (Camera, dict(id=IMPORT_CAMERA, site_id=SITE, name='Imported recordings',
                          media_path='offline-recording-imports', is_enabled=False, is_active=False)),
            (ModelVersion, live_fields),
            (ModelVersion, recording_fields),
        ):
            session.execute(insert(entity).values(**fields).on_conflict_do_nothing(index_elements=['id']))

    python = environment_python(root / 'vision-openvino/.venv')
    recording_python = environment_python(root / 'vision-gpu/.venv') if execution else python
    worker = root / 'vision/worker.py'
    probe = root / '.toolchain/ffmpeg/bin/ffprobe.exe'
    if not python.is_file() or not recording_python.is_file() or not probe.is_file():
        raise RuntimeError('Review Studio requires the local OpenVINO environment and ffprobe')
    imports = RecordingImportStore(private / 'recording-imports', probe)
    executor = RecordingExecutor()
    environment = _worker_environment() | {'YOLO_CONFIG_DIR': str(private / 'ultralytics'),
                                          'YOLO_AUTOINSTALL': 'false', 'PYTHONUTF8': '1'}
    recording_env = environment
    if execution:
        recording_env = environment | {'CUDA_VISIBLE_DEVICES': '0',
                                        'ALAIN_RECORDING_RUNTIME_MANIFEST_SHA256': execution['runtime_manifest_sha256']}
    _, weights, model_hash = recording_model
    input_size = 1280 if adaptive is not None else 640
    analysis_profile = None
    if adaptive is not None:
        analysis_profile = {'tracker_profile': 'confirmed-relative-center', 'input_size': input_size,
                            'model_sha256': model_hash, 'tracker': {'algorithm': 'motion_v2', 'min_confidence': .27,
                            'min_hits': 3, 'max_lost_seconds': 1.5, 'confirmed_relative_center_limit': .75}}

    def approved(item):
        recording = imports.get(item.input_id)
        if (recording is None or recording.path != item.path or recording.input_sha256 != item.input_sha256
                or item.model_path != weights or item.model_sha256 != model_hash):
            raise PrototypeRunError(503, 'local_recording_identity_mismatch')
        return recording

    def command_for(spec):
        argv = python_command(recording_python, [
            str(worker), '--input-file', str(spec.input.path), '--offline-origin', _stamp(spec.input.origin),
            '--offline-origin-kind', 'test', '--session-id', spec.session_id, '--weights', str(weights),
            '--engine', engine_name, '--device', device, '--cpu-threads', '6',
            '--cpu-core-type', 'any' if execution else 'performance',
            '--opencv-threads', '1', '--input-size', str(input_size), '--inference-requests', '1',
            '--tracker', 'motion', '--pipelined-output',
        ])
        argv.insert(1, '-B')
        if analysis_profile is not None:
            argv.extend(('--tracker-profile', analysis_profile['tracker_profile'], '--recording-model-sha256', model_hash))
            # Only the verified offline 1280 CUDA worker can overlap preprocessing.
            # Keep live, CPU and classification policies independent of scheduling.
            if execution is not None:
                argv.append('--recording-lookahead')
        return WorkerCommand(tuple(argv), root, recording_env, private / 'runs' / spec.run_id / 'worker-launch.json')

    def launch(spec):
        approved(spec.input)
        command = command_for(spec)
        _atomic(command.launch_receipt, {'run_id': spec.run_id, 'session_id': spec.session_id,
                                         'argv': command.argv, 'input_sha256': spec.input.input_sha256,
                                         'model_sha256': model_hash,
                                         'execution_profile': execution})
        return command

    def validate(command, spec):
        if (command != command_for(spec) or digest(approved(spec.input).path) != spec.input.input_sha256
                or digest(weights) != model_hash):
            raise PrototypeRunError(503, 'local_recording_worker_identity_mismatch')

    def retain(item, run_id, directory):
        recording = approved(item)
        output = directory / 'retained-input.mp4'
        try:
            retain_video(private, recording.path, directory, item.input_sha256, recording.size_bytes)
        except (OSError, ValueError) as exc:
            raise PrototypeRunError(503, 'local_recording_retention_mismatch') from exc
        duration = recording.duration_seconds
        receipt = {'mode': 'retained_input_copy', 'sha256': item.input_sha256, 'bytes': recording.size_bytes,
                   'duration_seconds': duration, 'duration_basis': 'measured_metadata' if duration else 'unknown'}
        manifest = directory / 'retention-manifest.json'
        _atomic(manifest, {'schema_version': 1, 'run_id': run_id, 'input_id': item.input_id,
                          'input_sha256': item.input_sha256, 'bytes': recording.size_bytes,
                          'mode': receipt['mode'], 'retained_file': output.name, 'origin': _stamp(item.origin),
                          'origin_kind': item.origin_kind, 'test_only': True, 'field_accepted': False})
        return receipt | {'manifest_sha256': digest(manifest)}

    frontend = private / 'frontend'
    shutil.copytree(root / 'frontend/dist', frontend, dirs_exist_ok=True)
    slot = AnalysisSlot()
    validator = AnalysisSupervisor(python, worker, weights, '', private, lambda: False,
                                  cpu_threads=6, cpu_core_type='performance', requested_engine='openvino')
    counts = {'version': 1, 'lines': []}
    camera_id = str(uuid5(SITE, 'unconfigured-file-camera'))
    run_config = RunConfig(1, camera_id, counts, None,
                           run_config_sha256(camera_id=camera_id, counting_context=counts, turning_context=None))
    controller = PrototypeRunController(
        private_root=private, session_factory=sessions, inputs={}, run_config=run_config,
        command_factory=launch, executor=executor, frame_validator=validator, retention_adapter=retain,
        analysis_slot=slot, recording_imports=imports, imported_camera_id=IMPORT_CAMERA,
        imported_command_factory=launch, imported_executor=executor, imported_command_validator=validate,
        imported_retention_adapter=retain, imported_model=recording_model, compress_recording_logs=True,
        imported_cpu_profile=(6, input_size, 1), imported_analysis_profile=analysis_profile,
        import_execution_profile=execution,
        classification_policy=recording_classification_policy(root, os.environ),
    )
    live_id, live_weights, live_hash = live_model
    live = LiveRunController(session_factory=sessions, site_id=SITE, model_id=live_id, model_sha256=live_hash,
                             kernel_factory=lambda _: RemoteWorker(live_weights), analysis_slot=slot, private_root=private)
    return create_prototype_app(controller=controller, session_factory=sessions, project_root=private,
                                frontend_dist=frontend, live_controller=live,
                                recording_pilot_runner=pilot_runner(root, python, environment),
                                recording_shadow={'slot': slot, 'runner': shadow_runner(root, environment),
                                                  'output': root / 'output/vision/uvh26-dashboard'})
