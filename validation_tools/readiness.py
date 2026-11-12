"""Preliminary, read-only P6 evidence inspection; never authorizes a release.

Artifact integrity is checked with existing P1/P3/P4 validators. Full P6 policy,
independent test use, uncertainty, representative live shadow and owner approval
are deliberately not inferred from editable local metadata or unit-test counts.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from dataset_tools.lifecycle import strict_json_object
from dataset_tools.paths import _absolute_path_without_reparse, _validate_relative_path, safe_file
from dataset_tools.validation import file_sha256, validate_dataset
from study_classification.bundle import load_bundle
from study_classification.contracts import bounded_slug
from training_tools.gates import validate_protocol

PROJECT_ROOT=Path(__file__).resolve().parents[1]
REQUEST_FIELDS={'schema_version','request_id','dataset_root','protocol','bundle_manifest','evaluation_input'}


def inspect_readiness(request_path: Path, *, project_root: Path=PROJECT_ROOT) -> dict:
    root=_absolute_path_without_reparse(Path(project_root))
    request_path=Path(request_path)
    request_path=safe_file(request_path.parent,request_path.name)
    request_hash=file_sha256(request_path)
    request=strict_json_object(request_path)
    if set(request)!=REQUEST_FIELDS or type(request['schema_version']) is not int or request['schema_version']!=1:
        raise ValueError('Release request fields/schema do not match version 1')
    bounded_slug(request['request_id'])
    for key in ('dataset_root','protocol','bundle_manifest','evaluation_input'):
        value=request[key]
        if value is None and key in ('bundle_manifest','evaluation_input'):continue
        _validate_relative_path(value)
    observed={request_path:request_hash}
    checks={}
    bindings={}
    invalid=False

    def observe(path,digest):
        if path in observed and observed[path]!=digest:
            # Keep the first observation as the snapshot anchor. A validator
            # seeing newer bytes must invalidate, never replace that anchor.
            raise ValueError('Conflicting observations during evidence inspection')
        observed.setdefault(path,digest)

    def record_file(relative):
        path=safe_file(root,relative)
        digest=file_sha256(path)
        observe(path,digest)
        return path,digest

    def load_json(relative):
        path,digest=record_file(relative)
        value=strict_json_object(path)
        if file_sha256(path)!=digest:raise ValueError('Input changed while parsing')
        return value

    dataset=None;dataset_report=None;protocol=None;bundle=None;evaluation=None
    try:
        dataset=load_json(request['dataset_root']+'/dataset_manifest.json')
        dataset_path=_absolute_path_without_reparse(root/request['dataset_root'])
        dataset_report=validate_dataset(dataset_path,require_reviewed=True)
        checks['dataset_artifacts']={
            'state':'passed' if dataset_report['ready_for_training'] else 'blocked',
            'ready_for_training':dataset_report['ready_for_training'],
            'scope':'artifact_integrity_and_review_metadata_only',
            'representativeness_verified':False,
            'counts':dataset_report['counts'],
            'issue_codes':sorted({error['code'] for error in dataset_report['errors']}),
        }
        for relative,digest in dataset_report['hashes'].items():
            observe(safe_file(dataset_path,relative),digest)
        bindings.update(dataset_version=dataset.get('dataset_version'),taxonomy_version=dataset.get('taxonomy_version'))
        try:
            _,bindings['dataset_lock_sha256']=record_file(request['dataset_root']+'/dataset_lock.json')
        except FileNotFoundError:pass
    except FileNotFoundError:
        checks['dataset_artifacts']={'state':'blocked','reason':'dataset_metadata_missing'}
    except (OSError,ValueError,TypeError,KeyError,RecursionError,OverflowError) as error:
        invalid=True
        checks['dataset_artifacts']={'state':'invalid','reason':'dataset_inspection_failed','error_type':type(error).__name__}
    try:
        path,digest=record_file(request['protocol'])
        if dataset is None:
            raw=strict_json_object(path)
            bounded_slug(raw.get('dataset_version'));bounded_slug(raw.get('taxonomy_version'))
            validate_protocol(path,raw)
            checks['training_protocol']={'state':'blocked','reason':'dataset_identity_unavailable','sha256':digest}
        else:
            protocol=validate_protocol(path,dataset)
            checks['training_protocol']={'state':'passed','status':protocol['status'],
                'sha256':protocol['sha256'],'scope':'P3_structure_recall_coverage_only',
                'full_p6_policy_verified':False,'approval_authenticated':False}
            bindings['protocol_sha256']=protocol['sha256']
    except FileNotFoundError:
        checks['training_protocol']={'state':'blocked','reason':'protocol_missing'}
    except (OSError,ValueError,TypeError,KeyError,RecursionError,OverflowError) as error:
        invalid=True
        checks['training_protocol']={'state':'invalid','reason':'protocol_validation_failed','error_type':type(error).__name__}
    if request['bundle_manifest'] is None:
        checks['composite_bundle']={'state':'blocked','reason':'bundle_not_supplied'}
    else:
        try:
            path,_=record_file(request['bundle_manifest'])
            bundle=load_bundle(path,allow_shadow=True)
            for name,path in bundle.files.items():observe(path,bundle.manifest['assets'][name]['sha256'])
            bindings.update(bundle_id=bundle.bundle_id,bundle_manifest_sha256=bundle.sha256)
            checks['composite_bundle']={'state':'passed','bundle_local_readiness_asserted':bundle.release_ready,
                'scope':'hashes_and_local_approval_metadata_not_P6_release',
                'readiness_reasons':list(bundle.readiness_reasons),'approval_authenticated':False}
            if dataset is not None and (bundle.manifest['taxonomy_version']!=dataset.get('taxonomy_version')
                    or bundle.provenance['taxonomy_sha256']!=dataset.get('taxonomy_sha256')):
                invalid=True
                checks['dataset_bundle_binding']={'state':'invalid','reason':'taxonomy_context_mismatch'}
            else:
                checks['dataset_bundle_binding']={'state':'passed' if dataset is not None else 'blocked',
                    'scope':'taxonomy_identity_and_hash_only_not_test_membership'}
        except FileNotFoundError:
            checks['composite_bundle']={'state':'blocked','reason':'bundle_file_missing'}
        except (OSError,ValueError,TypeError,KeyError,RecursionError,OverflowError) as error:
            invalid=True
            checks['composite_bundle']={'state':'invalid','reason':'bundle_validation_failed','error_type':type(error).__name__}
    if request['evaluation_input'] is None:
        checks['passage_evaluation']={'state':'blocked','reason':'evaluation_not_supplied'}
    else:
        try:
            from .evaluation import evaluate_file
            path,digest=record_file(request['evaluation_input'])
            evaluation=evaluate_file(path)
            if evaluation['input_sha256']!=digest:raise ValueError('Evaluation changed while inspecting')
            checks['passage_evaluation']={'state':'passed','scope':'offline_arithmetic_and_structural_validation',
                'data_kind':evaluation['data_kind'],'data_kind_verified':False,
                'input_sha256':digest,'input_accounting':evaluation['input_accounting'],
                'uncertainty_method':evaluation['uncertainty_method']}
            bindings['evaluation_input_sha256']=digest
            identity_matches=dataset is not None and all(evaluation[key]==dataset.get(key) for key in ('dataset_version','taxonomy_version'))
            if dataset is not None and not identity_matches:
                invalid=True
                checks['evaluation_dataset_identity']={'state':'invalid','reason':'evaluation_dataset_identity_mismatch'}
            else:
                checks['evaluation_dataset_identity']={'state':'passed' if identity_matches else 'blocked',
                    'scope':'version_identity_only','passage_membership_verified':False}
            if bundle is None:
                checks['evaluation_candidate_binding']={'state':'blocked','reason':'verified_bundle_unavailable'}
            else:
                expected={'bundle_id':bundle.bundle_id,'classifier_model_version':bundle.manifest['classifier_model_version'],
                    'taxonomy_version':bundle.manifest['taxonomy_version'],
                    'preprocessing_sha256':bundle.provenance['preprocessing_sha256'],'provenance':bundle.provenance}
                contexts=evaluation['provenance_contexts']
                consistent=bool(contexts) and all(all(context[key]==value for key,value in expected.items()) for context in contexts)
                checks['evaluation_candidate_binding']={'state':'passed' if consistent else 'invalid' if contexts else 'blocked',
                    'reason':'all_contexts_match_composite_candidate' if consistent else 'candidate_context_mismatch' if contexts else 'no_prediction_contexts'}
                invalid=invalid or bool(contexts) and not consistent
        except FileNotFoundError:
            checks['passage_evaluation']={'state':'blocked','reason':'evaluation_file_missing'}
        except (OSError,ValueError,TypeError,KeyError,RecursionError,OverflowError) as error:
            invalid=True
            checks['passage_evaluation']={'state':'invalid','reason':'evaluation_validation_failed','error_type':type(error).__name__}

    policy_reasons=['full_p6_protocol_not_frozen','uncertainty_precision_and_noninferiority_policy_not_approved']
    if protocol is None or protocol['status']!='approved':policy_reasons.append('training_protocol_not_approved')
    gates={
        'P6-01':policy_reasons,
        'P6-02':['independent_dataset_review_and_representativeness_not_verified'],
        'P6-03':['independent_sealed_test_use_not_verified','clustered_uncertainty_not_computed','rejection_policy_not_accepted'],
        'P6-04':['representative_generic_detection_tracking_noninferiority_not_verified'],
        'P6-05':['validated_passage_movement_interval_counts_not_verified'],
        'P6-06':['matched_cpu_baseline_candidate_measurement_not_verified','owner_approved_runtime_bounds_missing'],
        'P6-07':['representative_live_shadow_not_performed','candidate_specific_recovery_acceptance_not_verified'],
        'P6-08':['classifier_prerequisites_blocked','full_P5_acceptance_not_verified','classifier_owner_signoff_not_recorded'],
        'P6-09':['classifier_release_blocked','speed_recording_exports_and_live_study_acceptance_not_verified'],
    }
    if dataset_report is None or not dataset_report['ready_for_training']:gates['P6-02'].append('reviewed_frozen_dataset_missing')
    if bundle is None or not bundle.release_ready:gates['P6-03'].append('approved_composite_candidate_missing')
    if evaluation is None:gates['P6-03'].append('passage_evaluation_missing')
    elif evaluation['data_kind']!='real':gates['P6-03'].append('synthetic_evidence_cannot_validate_real_accuracy')
    if evaluation is not None and evaluation['unresolved_truth']['passages']:gates['P6-03'].append('unresolved_truth_requires_protocol_decision')
    changed=[]
    for path,digest in observed.items():
        try:
            if file_sha256(safe_file(path.parent,path.name))!=digest:changed.append(path.name)
        except (OSError,ValueError):changed.append(path.name)
    if changed:
        invalid=True
        checks['snapshot_consistency']={'state':'invalid','reason':'inputs_changed_during_inspection','changed_file_count':len(changed)}
    else:checks['snapshot_consistency']={'state':'passed','verified_files':len(observed)}
    # These are intentionally release blockers, not placeholder green gates.
    # This first tooling batch cannot authenticate approval or complete P6-08.
    snapshot=[(('project:'+path.relative_to(root).as_posix()) if path.is_relative_to(root)
               else 'request:'+path.name,digest) for path,digest in observed.items()]
    return {'schema_version':1,'report_type':'preliminary_release_readiness','request_id':request['request_id'],
        'request_valid':True,'state':'invalid' if invalid else 'blocked','checks':checks,
        'gates':{key:{'state':'blocked','reasons':reasons} for key,reasons in gates.items()},
        'bindings':bindings,'source_snapshot_sha256':hashlib.sha256(json.dumps(sorted(snapshot)).encode()).hexdigest(),
        'classifier_release_ready':False,'full_study_release_ready':False,'release_approved':False,
        'activation_performed':False,'camera_started':False,'test_pixels_decoded':False,
        'limitations':['This preliminary inspector checks local integrity and structural consistency, not authenticated approval or representative accuracy.',
            'P3 protocol approval covers its existing limited schema; it is not full P6 acceptance.',
            'Evaluation inventory membership, independent test use, cluster uncertainty and release evidence remain separate work.',
            'No runtime flag, model pointer, database or input artifact is changed.']}
