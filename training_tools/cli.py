"""Explicit offline training commands; no live model activation or downloads."""
from __future__ import annotations

import argparse
from contextlib import redirect_stdout
from dataclasses import fields
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import time

from dataset_tools.lifecycle import strict_json_object
from dataset_tools.paths import _absolute_path_without_reparse, safe_file
from dataset_tools.validation import file_sha256
from .gates import CANDIDATES, PROJECT_ROOT, live_activity, prepare_training, single_training_process, verify_training_inputs

DEFAULT_SETTINGS = PROJECT_ROOT / 'config/training/default-training.json'
ENVIRONMENT = PROJECT_ROOT / 'vision-training/.venv'


def write_json(path: Path, value: object):
    with path.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, indent=2, sort_keys=True, allow_nan=False)
        stream.write('\n')


def runtime_provenance(candidate: str) -> dict:
    if Path(sys.prefix).resolve() != ENVIRONMENT.resolve():
        raise ValueError('Training requires the isolated vision-training environment; use scripts/run-python.py --venv vision-training/.venv')
    from importlib.metadata import version
    manifest_path = PROJECT_ROOT / 'config/training/candidate-provenance.json'
    original_manifest_hash = file_sha256(manifest_path)
    source = strict_json_object(manifest_path)
    if source.get('schema_version') != 1 or source.get('class_order') != ['LV', 'MV', 'HV', 'MC']:
        raise ValueError('Candidate provenance class order/schema mismatch')
    selected = [item for item in source['candidates'] if item['candidate'] == candidate]
    if len(selected) != 1:
        raise ValueError('Candidate has no unique provenance decision')
    item = selected[0]
    if item.get('weights') != 'none' or item.get('pretrained') is not False or item.get('pretrained_artifact') is not None:
        raise ValueError('Only scratch architectures without pretrained artifacts are cleared')
    if item.get('decision') != 'scratch_architecture_only_no_pretrained_artifact':
        raise ValueError('Candidate architecture provenance decision is not supported')
    lock = PROJECT_ROOT / 'vision-training/uv.lock'
    if file_sha256(lock) != source['environment_lock_sha256']:
        raise ValueError('Training environment lock changed after candidate provenance was recorded')
    for name, expected in item['code_packages'].items():
        if version(name) != expected:
            raise ValueError(f'Installed package version differs from provenance: {name}')
    base = source['architecture_path_base']
    if base != 'vision-training/.venv/Lib/site-packages':
        raise ValueError('Architecture path base must be the isolated environment')
    architecture = safe_file(PROJECT_ROOT, base + '/' + item['architecture_file'])
    if file_sha256(architecture) != item['architecture_sha256']:
        raise ValueError('Installed architecture code differs from provenance')
    files = [lock, PROJECT_ROOT / 'vision-training/pyproject.toml', manifest_path, architecture,
             *(PROJECT_ROOT / 'training_tools' / name for name in
               ('__init__.py', 'data.py', 'gates.py', 'cli.py', 'models.py', 'metrics.py', 'engine.py',
                'export.py', 'calibration.py', 'review.py'))]
    hashes = {str(path.relative_to(PROJECT_ROOT)).replace('\\', '/'): file_sha256(path) for path in files}
    if (hashes['config/training/candidate-provenance.json'] != original_manifest_hash
            or hashes['vision-training/uv.lock'] != source['environment_lock_sha256']
            or hashes[str(architecture.relative_to(PROJECT_ROOT)).replace('\\', '/')] != item['architecture_sha256']):
        raise ValueError('Candidate code or environment changed during provenance validation')
    return {'candidate_decision': item, 'environment_lock_sha256': hashes['vision-training/uv.lock'],
            'code_and_environment_hashes': hashes}


def run_training(args) -> dict:
    # Fail dataset gates before importing heavy training frameworks or creating
    # output directories; an empty real draft cannot start training.
    plan = prepare_training(args.root, candidate=args.candidate, protocol_path=args.protocol)
    if not plan['valid']:
        return {**plan, 'operation': 'train_rejected'}
    from .calibration import partition_calibration
    from .review import reviewed_training_rows
    selections = getattr(args, 'reviewed_crops', None)
    sessions = getattr(args, 'calibration_session', None)
    budget = getattr(args, 'max_accepted_error', None)
    train_rows, review_hashes = (reviewed_training_rows(plan, selections) if selections
                                 else (plan['rows_train'], {}))
    tuning_rows, held_rows = partition_calibration(train_rows, plan['rows_validation'], sessions, budget)
    activity = live_activity()
    if activity['busy']:
        raise ValueError('Stop live capture and analysis before running offline CPU training')
    settings_hash = file_sha256(args.settings)
    config = strict_json_object(args.settings)
    if file_sha256(args.settings) != settings_hash:
        raise ValueError('Training settings changed while being parsed')
    if set(config) != {'schema_version', 'purpose', 'training', 'preprocessing', 'validation_views_per_group'} or type(config['schema_version']) is not int or config['schema_version'] != 1 or config['purpose'] != 'exploratory_cpu_pilot':
        raise ValueError('Training settings must match the exploratory CPU pilot contract')
    if type(config['validation_views_per_group']) is not int or not 1 <= config['validation_views_per_group'] <= 3:
        raise ValueError('Initial pilot supports one to three separated views per group')
    os.environ['CUDA_VISIBLE_DEVICES'] = ''
    os.environ['HIP_VISIBLE_DEVICES'] = ''
    os.environ['ONEDNN_DEFAULT_FPMATH_MODE'] = 'STRICT'
    os.environ['DNNL_DEFAULT_FPMATH_MODE'] = 'STRICT'
    os.environ['CI'] = 'true'  # Supported process-only OpenVINO telemetry opt-out.
    os.environ['YOLO_OFFLINE'] = 'true'
    os.environ['YOLO_AUTOINSTALL'] = 'false'
    os.environ['YOLO_CONFIG_DIR'] = str(PROJECT_ROOT / '.toolchain/training/ultralytics')
    from .engine import TrainingSettings, train_model
    from .data import GroupCropDataset, Preprocessing
    from .models import configure_cpu, load_checkpoint
    from .export import export_model
    allowed = {field.name for field in fields(TrainingSettings)}
    if not isinstance(config['training'], dict) or set(config['training']) - allowed:
        raise ValueError('Unknown training settings are not accepted')
    settings = TrainingSettings(**{**config['training'], 'candidate': args.candidate})
    settings.validate()
    prep = Preprocessing(input_size=settings.input_size, **config['preprocessing'])
    runtime = configure_cpu(settings.threads, settings.seed)
    import cv2
    cv2.setNumThreads(1)
    provenance = {**plan['provenance'], **runtime_provenance(args.candidate),
                  'settings_sha256': settings_hash, 'runtime': runtime,
                  'annotation_gate_counts': plan['counts'], 'live_activity_at_start': activity}
    metadata_snapshot = {args.settings.resolve(): provenance['settings_sha256']}
    if review_hashes:
        metadata_snapshot.update(review_hashes)
        provenance['reviewed_crops_sha256'] = sorted(review_hashes.values())
        provenance['selected_training_groups'] = len({row['physical_vehicle_group_id'] for row in train_rows})
    if sessions:
        provenance['held_out_calibration_sessions'] = sorted(sessions)
        provenance['max_accepted_error'] = budget
        provenance['calibration_views_per_group'] = config['validation_views_per_group']
    if args.protocol:
        metadata_snapshot[args.protocol.resolve()] = plan['provenance']['protocol']['sha256']
    root = _absolute_path_without_reparse(args.root)
    if not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', args.run_id) or args.run_id.split('.')[0] in {'con', 'prn', 'aux', 'nul', *(f'com{i}' for i in range(1, 10)), *(f'lpt{i}' for i in range(1, 10))}:
        raise ValueError('Run ID must be a new lowercase slug, excluding Windows device names')
    outdir = None
    training_data = validation_data = calibration_data = None
    with single_training_process():
        # Recheck after expensive imports and lock acquisition. Subsequent
        # batches poll at most once per two seconds; a user-started live pipeline
        # aborts this offline run rather than sending camera control commands.
        last_activity_check = [float('-inf')]
        def ensure_idle(force=False):
            moment = time.monotonic()
            if force or moment - last_activity_check[0] >= 2:
                if live_activity()['busy']:
                    raise ValueError('Live capture/analysis started; offline CPU run aborted')
                last_activity_check[0] = moment
        ensure_idle(force=True)
        runs = root / 'runs'
        runs.mkdir(exist_ok=True)
        _absolute_path_without_reparse(runs)
        destination = runs / args.run_id
        if os.path.lexists(destination):
            raise ValueError('Run directory already exists; training never overwrites or resumes it')
        destination.mkdir(exist_ok=False)
        outdir = destination
        try:
            write_json(outdir / 'provenance.json', provenance)
            write_json(outdir / 'preprocessing.json', prep.manifest())
            training_data = GroupCropDataset(root, train_rows, plan['assets'], prep,
                training=True, seed=settings.seed, max_views=config['validation_views_per_group'], activity_guard=ensure_idle)
            validation_data = GroupCropDataset(root, tuning_rows, plan['assets'], prep,
                training=False, seed=settings.seed, max_views=config['validation_views_per_group'], activity_guard=ensure_idle)
            options = {}
            if held_rows:
                calibration_data = GroupCropDataset(root, held_rows, plan['assets'], prep,
                    training=False, seed=settings.seed, max_views=config['validation_views_per_group'], activity_guard=ensure_idle)
                options.update(calibration_dataset=calibration_data, max_accepted_error=budget)
            report = train_model(training_data, validation_data, settings, outdir, provenance, **options)
            parity = None
            if args.export:
                ensure_idle(force=True)
                model = load_checkpoint(outdir / report['checkpoint'], expected_sha256=report['checkpoint_sha256'])
                tensors = [validation_data[index][0] for index in range(min(4, len(validation_data)))]
                parity = export_model(model, tensors, outdir / 'model.onnx', input_size=settings.input_size, run_openvino=True)
                write_json(outdir / 'export-parity.json', parity)
                if not parity.get('valid', parity.get('passed', False)):
                    raise ValueError('Export parity did not pass; candidate remains quarantined')
            ensure_idle(force=True)
            # Re-evaluate date-sensitive permission/retention gates too: an
            # overnight run can expire without a single source byte changing.
            refreshed = prepare_training(root, candidate=args.candidate, protocol_path=args.protocol)
            if not refreshed['valid'] or refreshed['input_hashes'] != plan['input_hashes']:
                raise ValueError('Frozen inputs or time-sensitive source permissions changed during training')
            for relative, expected in provenance['code_and_environment_hashes'].items():
                if file_sha256(safe_file(PROJECT_ROOT, relative)) != expected:
                    raise ValueError('Code/environment changed during training; run cannot complete')
            for path, expected in metadata_snapshot.items():
                if file_sha256(path) != expected:
                    raise ValueError('Training settings, evaluation protocol or review selections changed during training')
            model_card = {'schema_version': 1, 'candidate': args.candidate, 'class_order': ['LV', 'MV', 'HV', 'MC'],
                'precision': 'float32', 'device': 'cpu', 'pretrained': False,
                'dataset_version': plan['provenance']['dataset_version'],
                'taxonomy_version': plan['provenance']['taxonomy_version'],
                'dataset_lock_sha256': plan['provenance']['dataset_lock_sha256'],
                'preprocessing_sha256': file_sha256(outdir / 'preprocessing.json'),
                'provenance_sha256': file_sha256(outdir / 'provenance.json'),
                'checkpoint_sha256': report['checkpoint_sha256'], 'selected_for_release': False,
                'status': 'exploratory_unselected', 'final_test_pixels_accessed': False,
                'unknown_detection_validated': False, 'full_pipeline_accuracy_validated': False,
                'evaluation_protocol': plan['provenance']['protocol']}
            write_json(outdir / 'model-card.json', model_card)
            artifact_hashes = {path.name: file_sha256(path) for path in sorted(outdir.iterdir()) if path.is_file()}
            completed = {'schema_version': 1, 'valid': True, 'operation': 'train',
                'completed_at': datetime.now(timezone.utc).isoformat(), 'run_directory': str(outdir),
                'selected_for_release': False, 'final_test_pixels_accessed': False,
                'training': report, 'export_parity': parity,
                'loader_stats': {'train': dict(training_data.stats), 'validation': dict(validation_data.stats)},
                'artifact_hashes': artifact_hashes}
            write_json(outdir / 'run-report.json', completed)
            return completed
        except BaseException as exc:
            # Preserve failed artifacts for audit; no valid completion marker or
            # live activation is published. Keyboard interrupts release the lock.
            try:
                write_json(outdir / 'failed.json', {'schema_version': 1, 'status': 'quarantined',
                    'selected_for_release': False, 'error_type': type(exc).__name__, 'message': str(exc)})
            except OSError:
                pass
            raise
        finally:
            if training_data is not None:
                training_data.close()
            if validation_data is not None:
                validation_data.close()
            if calibration_data is not None:
                calibration_data.close()


def main(command: str, argv=None) -> int:
    parser = argparse.ArgumentParser(description='Offline scratch CPU classifier training; no camera or live model changes')
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--candidate', choices=sorted(CANDIDATES), default='mobilenet_v3_small')
    parser.add_argument('--protocol', type=Path)
    parser.add_argument('--json', action='store_true')
    if command == 'train':
        parser.add_argument('--run-id', required=True)
        parser.add_argument('--settings', type=Path, default=DEFAULT_SETTINGS)
        parser.add_argument('--reviewed-crops', type=Path, action='append',
                            help='Select frozen training groups with reviewed replay worksheets (repeatable)')
        parser.add_argument('--calibration-session', action='append',
                            help='Reserve a validation session from early stopping (repeatable)')
        parser.add_argument('--max-accepted-error', type=float,
                            help='Empirical error budget [0,1] for held-out calibration')
        parser.add_argument('--export', action='store_true', help='Export static FP32 probabilities and require ONNX/OpenVINO CPU parity')
    args = parser.parse_args(argv)
    try:
        # Third-party constructors/exporters may print diagnostic messages.
        # Preserve stdout as one machine-readable report for --json consumers.
        with redirect_stdout(sys.stderr):
            result = run_training(args) if command == 'train' else prepare_training(args.root,
                candidate=args.candidate, protocol_path=args.protocol)
        result['operation'] = result.get('operation', command)
        for key in ('rows_train', 'rows_validation', 'assets'):
            result.pop(key, None)
        code = 0 if result['valid'] else 1
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, RecursionError, OverflowError) as exc:
        result = {'schema_version': 1, 'valid': False, 'operation': command,
                  'selected_for_release': False, 'errors': [{'code': 'CPU_TRAINING_ERROR', 'message': str(exc)}]}
        code = 1
    if args.json:
        print(json.dumps(result, sort_keys=True, allow_nan=False))
    else:
        print(f"{command}: {'PASS' if result.get('valid') else 'FAIL'}; selected_for_release=False")
        for issue in result.get('errors', []):
            print(f"{issue['code']}: {issue['message']}")
        if result.get('run_directory'):
            print(result['run_directory'])
    return code
