"""Local draft initialization and exclusive, hash-bound dataset freeze.

Only explicit init/freeze commands write files. No camera, network, database or
model imports are used. A lock establishes local artifact integrity, not legal
permission, annotation truth or model quality.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import tempfile
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TAXONOMY = PROJECT_ROOT / 'config/taxonomies/alain-lvmvhv-mc-v1-draft.json'
LOCK_NAME = 'dataset_lock.json'
REVIEW_PATH = 'validation/export_validation.json'
ANNOTATION_QA_PATH = 'validation/annotation_qa.json'
REVIEW_ARTIFACTS = (
    'annotations/cvat_video.xml',
    'annotations/adjudication.jsonl',
    'exports/track_crops.jsonl',
)
REVIEW_CHECKS = (
    'native_export_reviewed', 'attributes_preserved', 'split_references_valid',
    'crop_bounds_verified', 'unresolved_examples_preserved',
)
CORE_FILES = ('dataset_manifest.json', 'taxonomy.json', 'permissions.jsonl',
              'manifest.jsonl', 'split_manifest.jsonl')
MAX_JSON_BYTES = 2 * 1024 * 1024


def sha256_file(path: Path) -> str:
    # Reuse the descriptor-identity and mutation checks, but perform a fresh
    # read for freeze/snapshot verification rather than trust a persisted cache.
    from .validation import file_sha256
    return file_sha256(path)


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'Duplicate JSON key: {key}')
        result[key] = value
    return result


def _reject_constant(value):
    raise ValueError(f'Non-finite JSON number: {value}')


def strict_json_object(path: Path) -> dict[str, Any]:
    with path.open('rb') as source:
        content = source.read(MAX_JSON_BYTES + 1)
    if len(content) > MAX_JSON_BYTES:
        raise ValueError('JSON object exceeds the 2 MiB bound')
    result = json.loads(content, object_pairs_hook=_unique_pairs, parse_constant=_reject_constant)
    if not isinstance(result, dict):
        raise ValueError('Expected one JSON object')
    pending = [result]
    while pending:
        item = pending.pop()
        if isinstance(item, float) and not math.isfinite(item):
            raise ValueError('Non-finite JSON number')
        if isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return result


def _safe_file(root: Path, relative: str) -> Path:
    # The shared checker also rejects Windows junction/ADS/device aliases.
    from .paths import safe_file
    return safe_file(root, relative)


def _utc_timestamp(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError('Expected a timezone-aware timestamp')
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError('Expected a timezone-aware timestamp')
    return parsed.astimezone(timezone.utc)


def _issue(code: str, message: str) -> dict[str, str]:
    return {'code': code, 'message': message}


def review_handoff(root: Path, dataset_version: str) -> dict[str, Any]:
    """Verify P2's hash-bound reviewer attestation without claiming truth."""
    report = strict_json_object(_safe_file(root, REVIEW_PATH))
    expected = {'schema_version', 'dataset_version', 'status', 'reviewed_by',
                'reviewed_at', 'artifact_hashes', 'checks'}
    if set(report) != expected or type(report.get('schema_version')) is not int or report['schema_version'] != 1:
        raise ValueError('P2 handoff fields/schema_version do not match the contract')
    if report['dataset_version'] != dataset_version or report['status'] != 'passed':
        raise ValueError('P2 handoff is not passed for this dataset version')
    if not isinstance(report['reviewed_by'], str) or not report['reviewed_by'].strip() or len(report['reviewed_by']) > 200:
        raise ValueError('P2 handoff needs a bounded reviewer label')
    if _utc_timestamp(report['reviewed_at']) > datetime.now(timezone.utc):
        raise ValueError('P2 handoff review cannot be in the future')
    if not isinstance(report['checks'], dict) or set(report['checks']) != set(REVIEW_CHECKS):
        raise ValueError('P2 handoff check names do not match the contract')
    if any(value is not True for value in report['checks'].values()):
        raise ValueError('All P2 handoff checks must pass')
    hashes = report['artifact_hashes']
    if not isinstance(hashes, dict) or set(hashes) != set(REVIEW_ARTIFACTS):
        raise ValueError('P2 handoff must bind all three reviewed artifacts')
    actual = {}
    for relative, expected_hash in hashes.items():
        if not isinstance(expected_hash, str) or not re.fullmatch(r'[a-f0-9]{64}', expected_hash):
            raise ValueError('P2 artifact hash must be lowercase SHA-256')
        actual[relative] = sha256_file(_safe_file(root, relative))
        if actual[relative] != expected_hash:
            raise ValueError(f'P2 handoff artifact changed: {relative}')
    # P2-generated handoffs also bind source/task mappings and review diagnostics.
    # Legacy manually supplied P1 handoffs remain explicit operator assertions.
    if os.path.lexists(root / ANNOTATION_QA_PATH):
        qa = strict_json_object(_safe_file(root, ANNOTATION_QA_PATH))
        if (type(qa.get('schema_version')) is not int or qa['schema_version'] != 1
                or qa.get('dataset_version') != dataset_version or qa.get('status') != 'passed'):
            raise ValueError('P2 annotation QA summary does not match the handoff')
        if qa.get('reviewed_by') != report['reviewed_by'] or qa.get('reviewed_at') != report['reviewed_at']:
            raise ValueError('P2 annotation QA reviewer differs from the handoff')
        inputs = qa.get('input_hashes')
        if not isinstance(inputs, dict) or not set((*CORE_FILES, *REVIEW_ARTIFACTS,
                'annotations/task_bindings.jsonl')).issubset(inputs):
            raise ValueError('P2 annotation QA omits source or task mapping hashes')
        for relative, expected_hash in inputs.items():
            if not isinstance(expected_hash, str) or not re.fullmatch(r'[a-f0-9]{64}', expected_hash):
                raise ValueError('P2 QA input hash must be lowercase SHA-256')
            observed = sha256_file(_safe_file(root, relative))
            if observed != expected_hash or (relative in actual and actual[relative] != observed):
                raise ValueError(f'P2 annotation QA input changed: {relative}')
            actual[relative] = observed
        actual[ANNOTATION_QA_PATH] = sha256_file(_safe_file(root, ANNOTATION_QA_PATH))
    return actual


def inspect_lock(root: Path) -> dict[str, Any]:
    """Read-only frozen snapshot verification; never repairs or rewrites it."""
    root = Path(root)
    result = {'exists': False, 'valid': False, 'errors': [], 'hashes': {}}
    candidate = root / LOCK_NAME
    if not candidate.exists() and not candidate.is_symlink():
        return result
    result['exists'] = True
    try:
        lock = strict_json_object(_safe_file(root, LOCK_NAME))
        required = {'schema_version', 'state', 'dataset_version', 'taxonomy_version',
                    'frozen_at', 'files', 'release_checks'}
        if set(lock) != required or type(lock.get('schema_version')) is not int or lock['schema_version'] != 1 or lock['state'] != 'frozen':
            raise ValueError('Frozen snapshot header does not match the contract')
        if _utc_timestamp(lock['frozen_at']) > datetime.now(timezone.utc):
            raise ValueError('Frozen snapshot time cannot be in the future')
        files = lock['files']
        if not isinstance(files, dict) or not files or len(files) > 200000:
            raise ValueError('Frozen file map must be nonempty and bounded')
        if not set((*CORE_FILES, *REVIEW_ARTIFACTS, REVIEW_PATH)).issubset(files):
            raise ValueError('Frozen snapshot omits required source/review artifacts')
        checks = lock['release_checks']
        if not isinstance(checks, dict) or set(checks) != {
                'hashes', 'rights', 'splits', 'reviewed_handoff', 'class_split_coverage'} or any(
                    value is not True for value in checks.values()):
            raise ValueError('Frozen release checks are incomplete')
        metadata = strict_json_object(_safe_file(root, 'dataset_manifest.json'))
        if lock['dataset_version'] != metadata.get('dataset_version') or lock['taxonomy_version'] != metadata.get('taxonomy_version'):
            raise ValueError('Frozen identity does not match dataset metadata')
        for relative, expected_hash in files.items():
            if not isinstance(expected_hash, str) or not re.fullmatch(r'[a-f0-9]{64}', expected_hash):
                raise ValueError('Frozen file map contains an invalid SHA-256')
            actual = sha256_file(_safe_file(root, relative))
            result['hashes'][relative] = actual
            if actual != expected_hash:
                raise ValueError(f'Frozen artifact changed: {relative}')
        result['valid'] = True
    except (OSError, ValueError, TypeError, RecursionError, OverflowError) as exc:
        result['errors'].append(_issue('frozen_snapshot_invalid', str(exc)))
    return result


def initialize_dataset(dataset_version: str, root: Path | None = None) -> dict[str, Any]:
    """Create empty ignored scaffolding, never permission or media records."""
    if not re.fullmatch(r'[a-z0-9][a-z0-9._-]{0,63}', dataset_version):
        raise ValueError('Dataset version must be a lowercase slug of 1–64 characters')
    reserved = {'con', 'prn', 'aux', 'nul', *(f'com{i}' for i in range(1, 10)), *(f'lpt{i}' for i in range(1, 10))}
    if dataset_version.split('.')[0] in reserved or dataset_version.endswith('.'):
        raise ValueError('Dataset version is reserved on Windows')
    base = PROJECT_ROOT / 'data/training'
    destination = Path(root) if root is not None else base / dataset_version
    destination = destination.absolute()
    if destination.name != dataset_version or not destination.resolve().is_relative_to(base.resolve()) or destination.resolve() == base.resolve():
        raise ValueError('Init root must be under project data/training and match the dataset version')
    for parent in (destination, *destination.parents):
        if parent.is_symlink() or (hasattr(parent, 'is_junction') and parent.is_junction()):
            raise ValueError('Init does not follow symlinks or junctions')
        if parent == PROJECT_ROOT:
            break
    if destination.exists():
        raise ValueError('Dataset root already exists; init never overwrites it')
    taxonomy = strict_json_object(DEFAULT_TAXONOMY)
    destination.mkdir(parents=True, exist_ok=False)
    for directory in ('media', 'permissions', 'annotations', 'exports', 'validation'):
        (destination / directory).mkdir()
    (destination / 'taxonomy.json').write_bytes(DEFAULT_TAXONOMY.read_bytes())
    for name in ('permissions.jsonl', 'manifest.jsonl', 'split_manifest.jsonl'):
        (destination / name).write_text('', encoding='utf-8')
    metadata = {'schema_version': 1, 'dataset_version': dataset_version,
                'taxonomy_version': taxonomy['version'],
                'taxonomy_sha256': sha256_file(destination / 'taxonomy.json'),
                'state': 'draft', 'intended_use': 'commercial',
                'created_at': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')}
    (destination / 'dataset_manifest.json').write_text(json.dumps(metadata, indent=2) + '\n', encoding='utf-8')
    return {'schema_version': 1, 'valid': True, 'dataset_version': dataset_version,
            'dataset_state': 'draft', 'ready_for_training': False, 'root': str(destination),
            'readiness_scope': 'artifact_integrity_and_review_metadata_only',
            'representativeness_validated': False,
            'message': 'Created empty draft only. No media, rights approval, annotations or training data were created.'}


def _coverage(root: Path) -> dict[str, dict[str, int]]:
    groups = defaultdict(set)
    with _safe_file(root, 'exports/track_crops.jsonl').open('rb') as source:
        while line := source.readline(MAX_JSON_BYTES + 1):
            if len(line) > MAX_JSON_BYTES:
                raise ValueError('Crop row exceeds the JSON line bound')
            if not line.strip():
                continue
            record = json.loads(line, object_pairs_hook=_unique_pairs, parse_constant=_reject_constant)
            if not isinstance(record, dict):
                raise ValueError('Crop row must be a JSON object')
            if record.get('human_label_status') in {'reviewed', 'adjudicated'} and record.get('study_class') in {'LV', 'MV', 'HV', 'MC'}:
                groups[(record.get('split'), record['study_class'])].add(record.get('physical_vehicle_group_id'))
    counts = {split: {label: len(groups[(split, label)]) for label in ('LV', 'MV', 'HV', 'MC')}
              for split in ('train', 'validation', 'test')}
    if any(count == 0 for values in counts.values() for count in values.values()):
        raise ValueError('Freeze requires at least one reviewed physical vehicle group per class in every split; this is not a statistical quality target')
    return counts


def freeze_dataset(root: Path) -> dict[str, Any]:
    """Require P1/P2 inputs and publish a single immutable marker exclusively."""
    from .validation import validate_dataset
    root = Path(root)
    if (root / LOCK_NAME).exists() or (root / LOCK_NAME).is_symlink():
        raise ValueError('Dataset already has a lock; freezing never overwrites or updates it')
    report = validate_dataset(root, require_reviewed=True)
    if not report['valid'] or not report.get('checks_complete', False):
        return {**report, 'ready_for_training': False, 'operation': 'freeze_rejected'}
    metadata = strict_json_object(_safe_file(root, 'dataset_manifest.json'))
    review_hashes = review_handoff(root, metadata['dataset_version'])
    coverage = _coverage(root)
    relatives = set(report.get('hashes', {})) | set(CORE_FILES) | set(review_hashes) | {REVIEW_PATH}
    files = {relative: sha256_file(_safe_file(root, relative)) for relative in sorted(relatives)}
    # Compare preflight hashes too: a writer must not replace data during freeze.
    if any(files.get(path) != value for path, value in report.get('hashes', {}).items()):
        raise ValueError('Dataset changed after validation; freeze was not published')
    if any(files[path] != value for path, value in review_hashes.items()):
        raise ValueError('Reviewed artifacts changed during freeze')
    lock = {'schema_version': 1, 'state': 'frozen', 'dataset_version': metadata['dataset_version'],
            'taxonomy_version': metadata['taxonomy_version'],
            'frozen_at': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
            'files': files, 'release_checks': {'hashes': True, 'rights': True, 'splits': True,
                                               'reviewed_handoff': True, 'class_split_coverage': True}}
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=root,
                                         prefix='.dataset-lock-', suffix='.tmp', delete=False) as output:
            temporary = Path(output.name)
            json.dump(lock, output, indent=2, sort_keys=True)
            output.write('\n'); output.flush(); os.fsync(output.fileno())
        # Same-volume exclusive publication: hard-link fails if target exists.
        # No unsafe overwrite fallback is used on unsupported filesystems.
        os.link(temporary, root / LOCK_NAME)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    frozen = validate_dataset(root, require_reviewed=True)
    return {**frozen, 'operation': 'freeze', 'lock_published': True,
            'class_split_coverage': coverage}
