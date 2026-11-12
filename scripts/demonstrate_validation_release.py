"""Demonstrate arithmetic and blocked real readiness without starting services.

Creates a new report directory under project output/vision. It never trains,
decodes media, opens a camera, writes a database or edits a model pointer.
"""
import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))

from dataset_tools.lifecycle import strict_json_object
from dataset_tools.paths import _absolute_path_without_reparse,_validate_relative_path
from validation_tools.cli import write_report
from validation_tools.evaluation import evaluate_file
from validation_tools.readiness import PROJECT_ROOT,inspect_readiness


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True,help='New directory under project output/vision')
    args=parser.parse_args(argv)
    destination=Path(os.path.abspath(os.fspath(args.output)))
    allowed=_absolute_path_without_reparse(PROJECT_ROOT/'output/vision')
    parent=_absolute_path_without_reparse(destination.parent)
    if not parent.is_relative_to(allowed):
        parser.error('Demo output must be inside project output/vision')
    _validate_relative_path(destination.name)
    destination.mkdir(exist_ok=False)
    fixture=PROJECT_ROOT/'config/validation/passage-evaluation.example.json'
    evaluated=evaluate_file(fixture)
    # Independently declared oracle for the eight fabricated passages.
    def require(condition):
        if not condition:raise ValueError('Demonstration oracle failed; no success report is produced')
    require(evaluated['data_kind']=='synthetic')
    require(evaluated['input_accounting']['ground_truth_passages']==8)
    require(evaluated['input_accounting']['missed_passages']==1)
    require(evaluated['input_accounting']['matched_tracks_without_assessment']==1)
    require(evaluated['end_to_end']['coverage']==3/8)
    require(evaluated['classifier_conditional']['coverage']==3/6)
    require(evaluated['end_to_end']['accuracy_on_accepted']==2/3)
    require(evaluated['release_approved'] is False and evaluated['activated'] is False)
    empty=copy.deepcopy(strict_json_object(fixture))
    scope=empty['ground_truth'][0]
    false_positive=next(event for event in empty['assessments'] if event['assessment_status']=='classified'
                        and (event['camera_id'],event['session_id'])==(scope['camera_id'],scope['session_id']))
    empty.update(evaluation_id='fabricated-empty-session-demo',ground_truth=[],matches=[],assessments=[false_positive],
        adjudicated_empty_sessions=[{**{key:scope[key] for key in (
            'site_id','capture_session_id','camera_id','session_id')},'adjudicated':True}])
    empty_path=destination/'synthetic-empty-session-input.json'
    write_report(empty,empty_path)
    empty_report=evaluate_file(empty_path)
    require(empty_report['input_accounting']['ground_truth_passages']==0)
    require(empty_report['input_accounting']['unmatched_classified_tracks']==1)
    predicted=false_positive['study_class']
    require(empty_report['end_to_end']['per_class'][predicted]['precision']==0)
    require(empty_report['end_to_end']['per_class'][predicted]['recall'] is None)
    require(empty_report['end_to_end']['coverage'] is None)
    readiness=inspect_readiness(PROJECT_ROOT/'config/validation/release-request.example.json')
    require(readiness['state']=='blocked')
    require(readiness['classifier_release_ready'] is False)
    require(readiness['full_study_release_ready'] is False)
    for name,report in (('synthetic-evaluation.json',evaluated),('synthetic-empty-session-evaluation.json',empty_report),
                        ('project-readiness.json',readiness)):
        write_report(report,destination/name)
    evidence={name:hashlib.sha256((destination/name).read_bytes()).hexdigest()
              for name in ('synthetic-evaluation.json','synthetic-empty-session-input.json',
                           'synthetic-empty-session-evaluation.json','project-readiness.json')}
    summary={'demonstration_passed':True,'environment':'existing CPython; stdlib metadata checks; no model runtime',
        'synthetic_passages':8,'missed_passages':1,'matched_tracks_without_assessment':1,
        'end_to_end_coverage':3/8,'classifier_conditional_coverage':3/6,
        'empty_session_ground_truth_passages':0,'empty_session_false_positives':1,
        'empty_session_precision':0,'empty_session_recall':None,'empty_session_coverage':None,
        'project_readiness':readiness['state'],'real_accuracy_measured':False,
        'release_approved':False,'activated':False,'camera_started':False,'database_written':False,
        'test_pixels_decoded':False,'report_sha256':evidence}
    write_report(summary,destination/'demonstration.json')
    print(json.dumps(summary,sort_keys=True))
    return 0


if __name__=='__main__':
    raise SystemExit(main())
