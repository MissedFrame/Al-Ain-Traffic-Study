"""Explicit one-to-one pilot references and complete-snapshot accounting."""
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from .contracts import aware, digest, validate_study
from .readiness import inspect_pipeline


def evaluate_references(document):
    refs={row['id']:row for row in document['references']}
    linked={};matches=[];extras=[];unscored=[]
    tolerance=document['protocol']['time_tolerance_seconds']
    for prediction in document['predictions']:
        ref_id=prediction['reference_id']
        if ref_id is None:
            extras.append(prediction['id']);continue
        if ref_id not in refs:raise ValueError('Prediction refers to absent reference')
        if ref_id in linked:raise ValueError('One reference cannot match multiple predictions')
        linked[ref_id]=prediction['id'];ref=refs[ref_id]
        if ref['session_id']!=prediction['session_id']:raise ValueError('Reference match crosses session boundary')
        delta=abs((aware(ref['occurred_at'])-aware(prediction['occurred_at'])).total_seconds())
        if tolerance is not None and delta>tolerance:raise ValueError('Reference match exceeds declared time tolerance')
        if ref['status']!='certain':
            unscored.append({'reference_id':ref_id,'prediction_id':prediction['id'],'reason':ref['status']});continue
        matches.append({'reference_id':ref_id,'prediction_id':prediction['id'],'delta_seconds':delta,
            'route_correct':None if ref['route'] is None or prediction['route'] is None else ref['route']==prediction['route'],
            'class_correct':None if ref['study_class'] is None or prediction['study_class'] is None else ref['study_class']==prediction['study_class']})
    certain=[row for row in refs.values() if row['status']=='certain']
    misses=[row['id'] for row in certain if row['id'] not in linked]
    def ratio(a,b):return a/b if b else None
    route=[row['route_correct'] for row in matches if row['route_correct'] is not None]
    classes=[row['class_correct'] for row in matches if row['class_correct'] is not None]
    known=sum(refs[row['reference_id']]['study_class'] is not None for row in matches)
    metrics={'recall':ratio(len(matches),len(certain)),
             'precision':ratio(len(matches),len(matches)+len(extras)),
             'route_accuracy':ratio(sum(route),len(route)),
             'class_accuracy':ratio(sum(classes),known)}
    thresholds=document['protocol']['thresholds']
    approved=bool(document['protocol']['approved_by'] and tolerance is not None and thresholds is not None
                  and all(value is not None for value in thresholds.values()))
    criteria={key:None if thresholds is None or thresholds['min_'+key] is None or value is None
              else value>=thresholds['min_'+key] for key,value in metrics.items()}
    metrics.update(class_coverage=ratio(len(classes),known),
                   class_accuracy_when_assigned=ratio(sum(classes),len(classes)))
    permission_scopes={row['scope'] for row in document['permissions'] if row['approved_by'] and row['evidence_ref']}
    uncovered=sorted({row['session_id'] for row in (*document['references'],*document['predictions'])}
                     -permission_scopes) if '*' not in permission_scopes else []
    return {'state':'exploratory','approval_metadata_complete':approved,'approval_authenticated':False,
        'data_kind':document['data_kind'],'data_kind_independently_verified':False,
        'matches':matches,'extras':extras,'misses':misses,'unscored_matches':unscored,
        'unresolved_references':[row['id'] for row in refs.values() if row['status']=='unresolved'],
        'excluded_references':[row['id'] for row in refs.values() if row['status']=='excluded'],
        'certain_reference_count':len(certain),'prediction_count':len(document['predictions']),
        'metrics':metrics,'criteria':criteria,'permissions_missing_sessions':uncovered,
        'wrong_routes':sum(row['route_correct'] is False for row in matches),
        'wrong_classes':sum(row['class_correct'] is False for row in matches),
        'class_known_matches':known,'class_assigned_matches':len(classes),
        'class_unassigned_matches':known-len(classes),'class_correct_matches':sum(classes),
        'route_unscored_matches':len(matches)-len(route),'class_unscored_matches':len(matches)-len(classes),
        'metric_scope':'Declared certain-reference inventory and explicit links only; extras are unmatched predictions, not independently proven false positives. General precision/recall requires complete independently frozen inventory.',
        'field_acceptance':False,'limitation':'Explicit human links and approval metadata are not independently authenticated; no automatic release or study sign-off.'}


def evaluate_study(document, project_root, derived=None):
    study=validate_study(document);derived=derived or {}
    if study['schema_version']==3:
        from .prototype_reports import evaluate_prototype
        return evaluate_prototype(study,project_root,derived.get('snapshot') or {})
    references=evaluate_references(study)
    pipeline=inspect_pipeline(Path(project_root),study['readiness_request'])
    recording=derived.get('recording',{'state':'not_checked','reason':'recording_adapter_not_supplied'})
    speed=derived.get('speed',{'state':'not_checked','reason':'speed_adapter_not_supplied'})
    snapshot=derived.get('snapshot')
    authoritative=bool(type(snapshot) is dict and type(snapshot.get('provenance')) is dict
                       and snapshot['provenance'].get('authoritative') is True)
    blockers=['independent_study_signoff_not_recorded','field_representativeness_not_verified']
    if study['data_kind']=='synthetic':blockers.append('synthetic_evidence_not_field_evidence')
    if not references['approval_metadata_complete']:blockers.append('pilot_protocol_not_fully_approved')
    if references['permissions_missing_sessions'] or not study['permissions']:blockers.append('approved_evidence_permissions_missing')
    if not study['references']:blockers.append('physical_reference_inventory_missing')
    if not study['survey']['approved_by']:blockers.append('survey_plan_not_approved')
    if not authoritative:blockers.append('authoritative_postgres_snapshot_missing')
    gates=[{'id':'pilot','state':'draft' if references['approval_metadata_complete'] else 'blocked',
            'reasons':([] if references['approval_metadata_complete'] else ['protocol_thresholds_or_approval_missing'])+
                      (['reference_inventory_missing'] if not study['references'] else [])},
           {'id':'cpu_pipeline','state':pipeline.get('state','blocked'),
            'reasons':['representative_reviewed_data_and_independent_release_evidence_required']},
           {'id':'recording_speed','state':'draft','reasons':['actual_calibration_and_recording_acceptance_required']},
           {'id':'study_package','state':'draft' if authoritative else 'blocked',
            'reasons':['independent_six_output_reconciliation_and_study_signoff_required']},
           {'id':'operations_72h','state':'blocked','reasons':['actual_continuous_72h_and_recovery_acceptance_not_established']}]
    return {'schema_version':1,'report_type':'study_workbench_evaluation','study_id':study['study_id'],
        'revision':study['revision'],'input_sha256':digest(study),'data_kind':study['data_kind'],
        'state':'draft','field_acceptance':False,'generated_at':datetime.now(timezone.utc).isoformat(),
        'references':references,'pipeline':pipeline,'recording':recording,'speed':speed,
        'snapshot':snapshot,'blockers':blockers,'gates':gates,
        'limitations':['Draft planning and local evidence arithmetic only. Approval metadata does not authenticate a study owner.',
                       '72 hours, representative footage, calibrated accuracy, and field acceptance require actual independent evidence.']}
