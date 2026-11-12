"""Standard-library dataset, protocol and concurrency gates for offline training."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

from dataset_tools.annotation import validate_track_crop_index, _jsonl
from dataset_tools.lifecycle import inspect_lock, review_handoff, strict_json_object
from dataset_tools.paths import safe_file
from dataset_tools.validation import file_sha256, validate_dataset
from . import CLASS_ORDER

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CANDIDATES = frozenset({'mobilenet_v3_small', 'yolov8n_cls'})


def validate_protocol(path: Path | None, metadata: dict) -> dict:
    """A missing protocol explicitly permits exploratory work, never release."""
    if path is None:
        return {'protocol_id': 'exploratory-no-approved-acceptance-targets',
                'status': 'draft', 'unit': 'physical_vehicle_group',
                'selection_split': 'validation', 'test_policy': 'sealed_not_decoded',
                'release_approved': False}
    original_hash = file_sha256(path)
    protocol = strict_json_object(path)
    if file_sha256(path) != original_hash:
        raise ValueError('Evaluation protocol changed while being parsed')
    required = {'schema_version', 'protocol_id', 'dataset_version', 'taxonomy_version',
                'status', 'unit', 'selection_split', 'test_policy', 'approved_by',
                'approved_at', 'acceptance'}
    if set(protocol) != required or type(protocol['schema_version']) is not int or protocol['schema_version'] != 1:
        raise ValueError('Evaluation protocol fields/schema_version do not match')
    if not isinstance(protocol['protocol_id'], str) or not re.fullmatch(r'[a-z0-9][a-z0-9._-]{0,127}', protocol['protocol_id']):
        raise ValueError('Protocol needs a bounded opaque ID')
    if any(protocol[key] != metadata[key] for key in ('dataset_version', 'taxonomy_version')):
        raise ValueError('Evaluation protocol does not match the dataset/taxonomy')
    if (protocol['status'] not in {'draft', 'approved'} or protocol['unit'] != 'physical_vehicle_group'
            or protocol['selection_split'] != 'validation' or protocol['test_policy'] != 'sealed_not_decoded'):
        raise ValueError('Protocol must preserve passage units, validation selection and sealed final test')
    acceptance = protocol['acceptance']
    if not isinstance(acceptance, dict) or set(acceptance) != {'per_class_recall', 'min_coverage'}:
        raise ValueError('Protocol acceptance fields do not match')
    recalls = acceptance['per_class_recall']
    if recalls is not None and (not isinstance(recalls, dict) or set(recalls) != set(CLASS_ORDER)):
        raise ValueError('Recall targets must cover exactly four study classes')
    values = [acceptance['min_coverage'], *(recalls.values() if isinstance(recalls, dict) else [])]
    if any(value is not None and (type(value) not in {int, float} or not 0 <= value <= 1) for value in values):
        raise ValueError('Acceptance targets must be null or finite values in [0,1]')
    if protocol['status'] == 'approved':
        if any(value is None for value in values) or recalls is None:
            raise ValueError('Approved protocol needs explicit recall and coverage targets')
        if not isinstance(protocol['approved_by'], str) or not protocol['approved_by'].strip() or len(protocol['approved_by']) > 200:
            raise ValueError('Approved protocol needs the actual bounded reviewer label')
        stamp = datetime.fromisoformat(str(protocol['approved_at']).replace('Z', '+00:00'))
        if stamp.tzinfo is None or stamp > datetime.now(timezone.utc):
            raise ValueError('Protocol approval time must be timezone-aware and not in the future')
    elif protocol['approved_by'] is not None or protocol['approved_at'] is not None:
        raise ValueError('Draft protocols cannot carry approval fields')
    return {**protocol, 'sha256': original_hash, 'release_approved': False}


def prepare_training(root: Path, *, candidate: str = 'mobilenet_v3_small',
                     protocol_path: Path | None = None) -> dict:
    """Validate frozen P1/P2 inputs; return only train/validation crop rows."""
    result = {'schema_version': 1, 'valid': False, 'errors': [], 'warnings': [],
              'rows_train': [], 'rows_validation': [], 'assets': {}, 'input_hashes': {},
              'provenance': {}, 'counts': {}, 'selected_for_release': False,
              'final_test_pixels_accessed': False}
    try:
        if not isinstance(candidate, str) or candidate not in CANDIDATES:
            raise ValueError('Only scratch MobileNetV3-Small and YOLOv8n-cls are supported')
        root = Path(root)
        frozen = validate_dataset(root, require_reviewed=True)
        if not frozen['valid'] or not frozen['ready_for_training']:
            result['errors'] = frozen['errors'] or [{'code': 'FROZEN_DATASET_REQUIRED', 'message': 'A reviewed, rights-checked frozen dataset is required'}]
            return result
        lock = inspect_lock(root)
        metadata = strict_json_object(safe_file(root, 'dataset_manifest.json'))
        review_hashes = review_handoff(root, metadata['dataset_version'])
        native = validate_track_crop_index(root)
        if not native['valid']:
            result['errors'] = native['errors']
            return result
        if native['qa'].get('pause_required'):
            raise ValueError('Annotation disagreement requires guide recalibration before training')
        if not lock['valid']:
            raise ValueError('Frozen lock is not valid')
        # A frozen input cannot omit task bindings or a current P2 review input.
        required = set(review_hashes) | {'annotations/task_bindings.jsonl'}
        if not required.issubset(lock['hashes']):
            raise ValueError('Frozen snapshot omits P2 source/task/review inputs; create a reviewed new version')
        rows = native['rows']
        counts = {'excluded_unresolved_or_not_applicable': 0, 'excluded_quality': 0,
                  'sealed_test_crop_rows': 0}
        for row in rows:
            if row['split'] == 'test':
                counts['sealed_test_crop_rows'] += 1
                continue
            if row['study_class'] not in CLASS_ORDER or row['human_label_status'] not in {'reviewed', 'adjudicated'}:
                counts['excluded_unresolved_or_not_applicable'] += 1
                continue
            # First pilot deliberately uses visibly clear, untruncated bodies.
            if row['visibility'] != 'clear' or row['truncation'] != 'none' or row['ambiguity_reason'] not in {None, 'generic_label_mismatch'}:
                counts['excluded_quality'] += 1
                continue
            result['rows_train' if row['split'] == 'train' else 'rows_validation'].append(row)
        for split, key in (('train', 'rows_train'), ('validation', 'rows_validation')):
            class_groups = {code: len({row['physical_vehicle_group_id'] for row in result[key]
                                     if row['study_class'] == code}) for code in CLASS_ORDER}
            if any(count == 0 for count in class_groups.values()):
                raise ValueError(f'{split} needs at least one eligible resolved group in every class after quality filtering')
            counts[split] = {'crop_rows': len(result[key]), 'physical_groups': sum(class_groups.values()),
                             'groups_by_class': class_groups}
        all_assets = _jsonl(root, 'manifest.jsonl')
        active_ids = {row['media_asset_id'] for row in (*result['rows_train'], *result['rows_validation'])}
        result['assets'] = {row['media_asset_id']: row for row in all_assets if row['media_asset_id'] in active_ids}
        protocol = validate_protocol(protocol_path, metadata)
        hashes = {**frozen['hashes'], **lock['hashes'], **review_hashes, **native['artifact_hashes'],
                  'dataset_lock.json': file_sha256(safe_file(root, 'dataset_lock.json'))}
        result['input_hashes'] = hashes
        result['provenance'] = {'dataset_version': metadata['dataset_version'],
            'taxonomy_version': metadata['taxonomy_version'], 'dataset_lock_sha256': hashes['dataset_lock.json'],
            'class_order': list(CLASS_ORDER), 'candidate': candidate, 'weights': 'none',
            'pretrained': False, 'protocol': protocol, 'final_test_policy': 'sealed_not_decoded',
            'source_scope': 'original_private_frames_only', 'purpose': 'exploratory_cpu_pilot',
            'selected_for_release': False}
        result['counts'] = counts
        result['valid'] = True
    except (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError) as exc:
        result['errors'].append({'code': 'TRAINING_GATE_FAILED', 'message': str(exc)})
        result['rows_train'], result['rows_validation'], result['assets'] = [], [], {}
    return result


def verify_training_inputs(root: Path, hashes: dict[str, str]) -> None:
    for relative, expected in hashes.items():
        if file_sha256(safe_file(Path(root), relative)) != expected:
            raise ValueError(f'Frozen training input changed: {relative}')


def live_activity() -> dict:
    """Inspect only local application health; never start or stop any service."""
    try:
        with urlopen('http://127.0.0.1:8000/api/system/status', timeout=2) as response:
            raw = response.read(256 * 1024 + 1)
        if len(raw) > 256 * 1024:
            raise ValueError('Local health response exceeds bound')
        status = json.loads(raw)
        busy = any(status[part].get('desired_running') is True or status[part].get('state') != 'stopped'
                   for part in ('camera', 'analysis'))
        return {'reachable': True, 'busy': busy}
    except (URLError, TimeoutError, ConnectionError, OSError):
        return {'reachable': False, 'busy': False, 'detail': 'Local application unavailable; no camera command was sent'}


@contextmanager
def single_training_process():
    """Exclusive marker; a stale marker requires explicit operator inspection."""
    path = PROJECT_ROOT / '.toolchain/cpu-training-process.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('x', encoding='utf-8') as stream:
        json.dump({'pid': os.getpid(), 'started_at': datetime.now(timezone.utc).isoformat()}, stream)
    identity = path.stat()
    try:
        yield
    finally:
        try:
            current = path.stat()
            if (current.st_dev, current.st_ino) == (identity.st_dev, identity.st_ino):
                path.unlink()
        except FileNotFoundError:
            pass
