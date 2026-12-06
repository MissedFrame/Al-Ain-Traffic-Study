"""Read-only composite bundle checks and exclusive/atomic pointer publication."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile

from dataset_tools.lifecycle import strict_json_object
from dataset_tools.paths import safe_file, _absolute_path_without_reparse
from dataset_tools.validation import file_sha256
from . import CLASS_ORDER
from .contracts import bounded_slug, canonical_uuid, sha256_hex, utc_time

ASSETS = ('detector', 'tracker', 'classifier', 'taxonomy', 'preprocessing', 'calibration', 'model_card', 'validation')
TRACKER_CONFIG = {'algorithm': 'motion_v1', 'max_lost_seconds': 1.5, 'min_hits': 3,
                  'input_size': 640, 'detection_profile': 'standard'}
OFFLINE_TRACKER_CONFIG = {**TRACKER_CONFIG, 'algorithm': 'motion_v2', 'min_confidence': 0.27}


def tracker_config_sha256(config):
    encoded = json.dumps(config, sort_keys=True, separators=(',', ':')) + '\n'
    return sha256(encoded.encode('utf-8')).hexdigest()


@dataclass(frozen=True)
class Bundle:
    path: Path
    manifest: dict
    files: dict
    sha256: str
    release_ready: bool
    readiness_reasons: tuple

    @property
    def bundle_id(self):
        return self.manifest['bundle_id']

    @property
    def provenance(self):
        return {**{name + '_sha256': self.manifest['assets'][name]['sha256'] for name in
                ('detector', 'tracker', 'classifier', 'taxonomy', 'preprocessing', 'calibration')},
                'engine': 'openvino', 'device': 'CPU', 'precision': 'float32'}


def load_bundle(path: Path, *, expected_detector_sha256=None, expected_tracker_sha256=None,
                allow_shadow=False, allow_offline_motion_v2=False) -> Bundle:
    tracker_config = OFFLINE_TRACKER_CONFIG if allow_offline_motion_v2 else TRACKER_CONFIG
    if allow_offline_motion_v2 and (expected_detector_sha256 is None
            or expected_tracker_sha256 != tracker_config_sha256(tracker_config)):
        raise ValueError('Offline motion_v2 requires the active detector and exact tracker hashes')
    path = Path(path)
    root = _absolute_path_without_reparse(path.parent)
    path = safe_file(root, path.name)
    initial = file_sha256(path)
    manifest = strict_json_object(path)
    if set(manifest) != {'schema_version','bundle_id','classifier_model_version','taxonomy_version',
            'class_order','assets','runtime','policy'} or type(manifest['schema_version']) is not int or manifest['schema_version'] != 1:
        raise ValueError('Composite bundle schema/fields mismatch')
    canonical_uuid(manifest['bundle_id'])
    bounded_slug(manifest['classifier_model_version'])
    bounded_slug(manifest['taxonomy_version'])
    if manifest['class_order'] != list(CLASS_ORDER) or not isinstance(manifest['assets'], dict) or set(manifest['assets']) != set(ASSETS):
        raise ValueError('Composite assets or class order missing/mismatched')
    files = {}
    for name, item in manifest['assets'].items():
        if not isinstance(item, dict) or set(item) != {'path','sha256'}:
            raise ValueError('Bundle asset must contain only a local path and SHA-256')
        sha256_hex(item['sha256'])
        files[name] = safe_file(root, item['path'])
        limit = 1024*1024*1024 if name=='detector' else 128*1024*1024 if name=='classifier' else 2*1024*1024
        if files[name].stat().st_size>limit:
            raise ValueError('Bundle asset exceeds the supported local file bound')
        if file_sha256(files[name]) != item['sha256']:
            raise ValueError(f'Bundle asset hash changed: {name}')
    for name, expected in (('detector', expected_detector_sha256), ('tracker', expected_tracker_sha256)):
        if expected is not None and manifest['assets'][name]['sha256'] != expected:
            raise ValueError('Bundle does not match the active detector/tracker rollback unit')
    runtime = manifest['runtime']
    if not isinstance(runtime, dict) or set(runtime) != {'engine','device','precision','threads'} or (
            runtime['engine'],runtime['device'],runtime['precision']) != ('openvino','CPU','float32'):
        raise ValueError('Only explicit OpenVINO CPU FP32 classification is supported')
    if type(runtime['threads']) is not int or not 1 <= runtime['threads'] <= 4:
        raise ValueError('Classifier needs a bounded one-to-four CPU thread allocation')
    policy = manifest['policy']
    policy_fields = {'min_views','min_separation_seconds','deadline_seconds','max_evidence','max_tracks',
                     'retention_seconds','min_confidence','max_outstanding','max_owned_bytes'}
    if not isinstance(policy, dict) or set(policy) != policy_fields:
        raise ValueError('Bundle policy fields do not match')
    for key, low, high in (('min_views',3,5),('max_evidence',3,5),('max_tracks',1,512),
                          ('max_outstanding',1,16),('max_owned_bytes',4096,32*1024*1024)):
        if type(policy[key]) is not int or not low <= policy[key] <= high:
            raise ValueError(f'Bundle policy {key} exceeds bounded integration limits')
    for key, low, high in (('min_separation_seconds',0.5,10),('deadline_seconds',0.1,30),
                          ('retention_seconds',1,300),('min_confidence',0,1)):
        value = policy[key]
        if type(value) not in {int,float} or not low <= value <= high:
            raise ValueError(f'Bundle policy {key} is invalid')
    if policy['min_views'] > policy['max_evidence']:
        raise ValueError('Evidence capacity must support the minimum separated views')
    if policy['retention_seconds'] < policy['deadline_seconds']:
        raise ValueError('Retention must cover the classifier deadline')
    tracker = strict_json_object(files['tracker'])
    if tracker != tracker_config:
        raise ValueError('Bundle tracker configuration differs from the supported current pipeline')
    taxonomy = strict_json_object(files['taxonomy'])
    if taxonomy.get('version') != manifest['taxonomy_version'] or [item.get('code') for item in taxonomy.get('classes', [])] != list(CLASS_ORDER):
        raise ValueError('Bundle taxonomy version/class order differs')
    prep = strict_json_object(files['preprocessing'])
    from .preprocessing import validate_preprocessing
    validate_preprocessing(prep)
    calibration = strict_json_object(files['calibration'])
    card = strict_json_object(files['model_card'])
    validation = strict_json_object(files['validation'])
    reasons = []
    asset_hashes={name:manifest['assets'][name]['sha256'] for name in ASSETS}
    if (card.get('selected_for_release') is not True or card.get('status') != 'approved'
            or card.get('class_order') != list(CLASS_ORDER) or card.get('taxonomy_version') != manifest['taxonomy_version']):
        reasons.append('classifier_not_approved')
    if (card.get('classifier_sha256')!=asset_hashes['classifier']
            or card.get('preprocessing_sha256')!=asset_hashes['preprocessing']):
        reasons.append('classifier_approval_hash_mismatch')
    if (calibration.get('class_order') != list(CLASS_ORDER) or calibration.get('method') != 'validated_rejection'
            or calibration.get('project_acceptance_evaluated') is not True
            or calibration.get('threshold') != policy['min_confidence']):
        reasons.append('calibration_not_validated')
    if calibration.get('classifier_sha256')!=asset_hashes['classifier']:
        reasons.append('calibration_model_hash_mismatch')
    if (validation.get('real_data_validated') is not True or validation.get('parity_passed') is not True
            or validation.get('project_acceptance_evaluated') is not True):
        reasons.append('real_data_acceptance_missing')
    else:
        try:
            if not isinstance(validation.get('approved_by'), str) or not 1 <= len(validation['approved_by'].strip()) <= 200:
                raise ValueError('Missing approval label')
            if utc_time(validation.get('approved_at')) > datetime.now(timezone.utc):
                raise ValueError('Future approval')
        except (ValueError,TypeError):
            reasons.append('approval_record_invalid')
    validation_context = ('classifier', 'preprocessing', 'taxonomy', 'calibration')
    if allow_offline_motion_v2:
        validation_context += ('detector', 'tracker')
    if any(validation.get(name+'_sha256') != asset_hashes[name] for name in validation_context):
        reasons.append('validation_context_hash_mismatch')
    for name in ASSETS:
        if file_sha256(files[name]) != manifest['assets'][name]['sha256']:
            raise ValueError('Bundle changed during validation')
    if file_sha256(path) != initial:
        raise ValueError('Bundle manifest changed during validation')
    if reasons and not allow_shadow:
        raise ValueError('Bundle is not ready: ' + ','.join(reasons))
    return Bundle(path, manifest, files, initial, not reasons, tuple(reasons))


def load_pointer(path: Path, **kwargs):
    path = Path(path)
    value = strict_json_object(safe_file(path.parent, path.name))
    if set(value) != {'schema_version','manifest_path','manifest_sha256','bundle_id'} or type(value['schema_version']) is not int or value['schema_version'] != 1:
        raise ValueError('Bundle pointer fields/schema mismatch')
    target = safe_file(path.parent, value['manifest_path'])
    if file_sha256(target) != sha256_hex(value['manifest_sha256']):
        raise ValueError('Atomic bundle pointer references changed contents')
    bundle = load_bundle(target, **kwargs)
    if bundle.bundle_id != value['bundle_id']:
        raise ValueError('Pointer bundle identity differs')
    return bundle


def select_pointer(pointer: Path, manifest: Path, **kwargs):
    """Select a verified complete release bundle; never edits model/runtime files."""
    pointer, manifest = Path(pointer), Path(manifest)
    parent = _absolute_path_without_reparse(pointer.parent)
    manifest = safe_file(parent, manifest.resolve().relative_to(parent).as_posix())
    if pointer.is_symlink() or (hasattr(pointer,'is_junction') and pointer.is_junction()):
        raise ValueError('Bundle pointer cannot be a reparse point')
    bundle = load_bundle(manifest, **kwargs)
    if not bundle.release_ready:
        raise ValueError('An exploratory bundle cannot be activated or selected for rollback')
    value = {'schema_version':1,'manifest_path':manifest.relative_to(parent).as_posix(),
             'manifest_sha256':bundle.sha256,'bundle_id':bundle.bundle_id}
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=parent,prefix='.bundle-pointer-',suffix='.tmp',delete=False,mode='w',encoding='utf-8') as output:
            temporary = Path(output.name)
            json.dump(value,output,sort_keys=True,allow_nan=False)
            output.write('\n');output.flush();os.fsync(output.fileno())
        if file_sha256(manifest) != bundle.sha256:
            raise ValueError('Manifest changed before selection')
        if any(file_sha256(bundle.files[name])!=bundle.manifest['assets'][name]['sha256'] for name in ASSETS):
            raise ValueError('Bundle assets changed before pointer publication')
        os.replace(temporary,pointer)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return value
