import copy
import csv
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from study_tools.contracts import new_study, validate_study, digest, aware
from study_tools.acceptance import evaluate_study, evaluate_references
from study_tools.reporting import build_package, spreadsheet_safe, tables_for
from study_tools.cli import main

ROOT=Path(__file__).resolve().parents[2]


def reference(id='r1',**changes):
    row={'id':id,'occurred_at':'2026-11-11T00:00:00Z','session_id':'s1','route':'north:left:west',
         'study_class':'LV','status':'certain','reason':None};row.update(changes);return row


def prediction(id='p1',**changes):
    row={'id':id,'occurred_at':'2026-11-11T00:00:00Z','session_id':'s1','route':'north:left:west',
         'study_class':'LV','reference_id':'r1'};row.update(changes);return row


def study():return new_study('Draft test','Test site')


def evaluate(value,derived=None):
    with patch('study_tools.acceptance.inspect_pipeline',return_value={'state':'blocked'}):
        return evaluate_study(value,ROOT,derived)


class ContractsTests(unittest.TestCase):
    def test_draft_default_is_real_but_no_evidence(self):
        value=study();self.assertEqual(value['data_kind'],'real');self.assertEqual(value['predictions'],[])
        self.assertFalse(evaluate(value)['field_acceptance'])

    def test_no_alias_mutation(self):
        value=study();validated=validate_study(value);validated['permissions'].append({})
        self.assertEqual(value['permissions'],[])

    def test_rejects_unknown_top_keys(self):
        value=study();value['release_approved']=True
        with self.assertRaises(ValueError):validate_study(value)

    def test_rejects_nan_bool_and_bad_zone(self):
        for field,bad in [('revision',True),('timezone','Bogus/Zone')]:
            value=study();value[field]=bad
            with self.assertRaises(ValueError):validate_study(value)
        value=study();value['protocol']['time_tolerance_seconds']=float('nan')
        with self.assertRaises(ValueError):validate_study(value)

    def test_aware_and_order(self):
        for start,end in [('2026-11-11T00:00:00','2026-11-12T00:00:00Z'),('2026-11-12T00:00:00Z','2026-11-11T00:00:00Z')]:
            value=study();value['survey'].update(start=start,end=end)
            with self.assertRaises(ValueError):validate_study(value)

    def test_traversal_readiness(self):
        value=study();value['readiness_request']='../private.json'
        with self.assertRaises(ValueError):validate_study(value)

    def test_duplicate_ids_and_classes(self):
        value=study();value['references']=[reference(),reference()]
        with self.assertRaises(ValueError):validate_study(value)
        value['references']=[reference(study_class='car')]
        with self.assertRaises(ValueError):validate_study(value)

    def test_approval_pair(self):
        value=study();value['protocol']['approved_by']='Owner'
        with self.assertRaises(ValueError):validate_study(value)

    def test_source_selection_scope(self):
        value=study();value['source_selection']['camera_ids']=['bad']
        with self.assertRaises(ValueError):validate_study(value)


class ReferenceTests(unittest.TestCase):
    def test_class_accuracy_includes_unassigned_known_matches(self):
        value=study()
        value['references']=[reference(f'r{i}', study_class='RIGID2') for i in range(10)]
        value['predictions']=[prediction(f'p{i}', reference_id=f'r{i}', study_class=None if i else 'RIGID2')
                              for i in range(10)]
        result=evaluate_references(validate_study(value))
        self.assertEqual(result['metrics']['class_accuracy'],.1)
        self.assertEqual(result['metrics']['class_coverage'],.1)
        self.assertEqual(result['metrics']['class_accuracy_when_assigned'],1)
        self.assertEqual(result['class_unassigned_matches'],9)

    def test_one_to_one_accounting_and_errors(self):
        value=study();value['references']=[reference(),reference('r2'),reference('r3',status='unresolved',reason='clipped')]
        value['predictions']=[prediction(route='north:right:east',study_class='MV'),prediction('p2',reference_id=None),prediction('p3',reference_id='r3')]
        result=evaluate_references(validate_study(value))
        self.assertEqual((len(result['matches']),len(result['extras']),len(result['misses']),len(result['unscored_matches'])),(1,1,1,1))
        self.assertEqual(result['wrong_routes'],1);self.assertEqual(result['wrong_classes'],1)
        self.assertEqual(result['metrics']['recall'],.5);self.assertEqual(result['metrics']['precision'],.5)
        self.assertFalse(result['field_acceptance'])

    def test_duplicate_match_and_missing_reference_fail(self):
        value=study();value['references']=[reference()];value['predictions']=[prediction(),prediction('p2')]
        with self.assertRaises(ValueError):evaluate_references(value)
        value['predictions']=[prediction(reference_id='absent')]
        with self.assertRaises(ValueError):evaluate_references(value)

    def test_cross_session_and_tolerance_fail(self):
        value=study();value['references']=[reference()];value['predictions']=[prediction(session_id='s2')]
        with self.assertRaises(ValueError):evaluate_references(value)
        value['predictions']=[prediction(occurred_at='2026-11-11T00:00:02Z')];value['protocol']['time_tolerance_seconds']=1
        with self.assertRaises(ValueError):evaluate_references(value)

    def test_empty_metrics_are_null_never_full_accuracy(self):
        result=evaluate_references(study())
        self.assertTrue(all(value is None for value in result['metrics'].values()))

    def test_no_automatic_matching(self):
        value=study();value['references']=[reference()];value['predictions']=[prediction(reference_id=None)]
        result=evaluate_references(value)
        self.assertEqual(result['extras'],['p1']);self.assertEqual(result['misses'],['r1'])

    def test_permission_and_synthetic_never_field_acceptance(self):
        value=study();value['data_kind']='synthetic';value['references']=[reference()]
        result=evaluate(value)
        self.assertIn('s1',result['references']['permissions_missing_sessions'])
        self.assertIn('synthetic_evidence_not_field_evidence',result['blockers'])


class ReportingTests(unittest.TestCase):
    def snapshot(self):
        return {'events':[{'id':'e1','occurred_at':'2026-11-11T00:00:00Z','session_id':'s1','study_class':None},
                          {'id':'e2','occurred_at':'2026-11-11T00:15:00Z','session_id':'s1','study_class':'LV'}],
                'turning_events':[{'id':'t1','occurred_at':'2026-11-11T00:00:00Z','route':'north:left:west'}],
                'assessments':[],'provenance':{'scope':'unit synthetic snapshot','authoritative':True}}

    def test_independent_grains_and_manual_predictions_not_totals(self):
        value=study();value['predictions']=[prediction(reference_id=None)]*5
        # Build study with unique manual IDs to demonstrate that package totals remain PG input only.
        value['predictions']=[prediction('p'+str(i),reference_id=None) for i in range(5)]
        result=evaluate(value,{'snapshot':self.snapshot()});tables,counts=tables_for(value,result)
        self.assertEqual(counts['passages'],2);self.assertEqual(counts['turning_events'],1)
        self.assertEqual(counts['volume_totals_by_interval'],{'15':2,'60':2,'1440':2})
        self.assertEqual({row['study_class']:row['observed_passages'] for row in tables['class_summary']},{'LV':1,'UNKNOWN':1})

    def test_unknown_intervals_not_filled_with_zero(self):
        value=study();tables,counts=tables_for(value,evaluate(value))
        self.assertEqual(tables['volumes'],[]);self.assertTrue(counts['missing_buckets_are_unknown'])

    def test_dst_repeated_hour_preserved_and_23_25_hour_days(self):
        value=study();value['timezone']='America/New_York'
        snapshot={'events':[{'id':'a','occurred_at':'2026-11-01T05:30:00Z'},
                            {'id':'b','occurred_at':'2026-11-01T06:30:00Z'}],'turning_events':[],'assessments':[],
                  'provenance':{'authoritative':True,'scope':'unit synthetic snapshot'}}
        tables,_=tables_for(value,evaluate(value,{'snapshot':snapshot}))
        hours=[row for row in tables['volumes'] if row['interval_minutes']==60]
        self.assertEqual(len(hours),2);self.assertNotEqual(hours[0]['bucket_start_local'],hours[1]['bucket_start_local'])
        self.assertEqual((aware('2026-03-09T00:00:00-04:00')-aware('2026-03-08T00:00:00-05:00')).total_seconds()/3600,23)
        self.assertEqual((aware('2026-11-02T00:00:00-05:00')-aware('2026-11-01T00:00:00-04:00')).total_seconds()/3600,25)

    def test_formula_neutralization(self):
        for value in ('=1+2',' +SUM(A1)','-1+4','@evil'):self.assertTrue(spreadsheet_safe(value).startswith("'"))
        self.assertEqual(spreadsheet_safe(-4),-4)

    def test_duplicate_source_ids_fail(self):
        value=study();snapshot=self.snapshot();snapshot['events'].append(snapshot['events'][0])
        with self.assertRaises(ValueError):tables_for(value,evaluate(value,{'snapshot':snapshot}))

    def test_generic_class_is_never_study_class(self):
        value=study();snapshot=self.snapshot();snapshot['events'][0]['study_class']='car'
        with self.assertRaises(ValueError):tables_for(value,evaluate(value,{'snapshot':snapshot}))

    def test_diagram_renders_actual_route_geometry_and_unknown_topology(self):
        from study_tools.reporting import _diagram
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'diagram.svg';_diagram(path,[{'route':'north:left:west','observed_turning_events':3},
                {'route':'unknown','observed_turning_events':2}]);svg=path.read_text(encoding='utf-8')
            self.assertIn('data-route="north:left:west"',svg)
            self.assertIn('M150 55 Q130 130 55 150',svg)
            self.assertIn('left: 3',svg);self.assertIn('Unmapped topology rows: 1',svg)
            self.assertIn('N/A — no scoped route rows',svg)

    def test_peaks_missing_evidence_no_candidate(self):
        value=study();tables,_=tables_for(value,evaluate(value,{'snapshot':self.snapshot()}))
        self.assertEqual([row['status'] for row in tables['peak_eligibility']],['no_candidate']*3)
        self.assertTrue(all(row['observed_count'] is None for row in tables['peak_eligibility']))

    def test_package_all_files_hash_and_workbook_reconciliation(self):
        from openpyxl import load_workbook
        value=study();result=evaluate(value,{'snapshot':self.snapshot()})
        before=digest(value);evaluation_before=digest(result)
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'package';manifest=build_package(value,result,path)
            self.assertFalse(manifest['field_acceptance']);self.assertEqual(len(manifest['six_outputs']),6)
            for file in manifest['files']:self.assertEqual(hashlib.sha256((path/file['name']).read_bytes()).hexdigest(),file['sha256'])
            self.assertTrue((path/'report.pdf').read_bytes().startswith(b'%PDF'))
            book=load_workbook(path/'study.xlsx',data_only=False)
            self.assertEqual(book['raw_passages'].max_row,3);self.assertEqual(book['raw_turning_events'].max_row,2)
            self.assertIn('DRAFT', (path/'turning-diagram.svg').read_text())
            with self.assertRaises(FileExistsError):build_package(value,result,path)
        self.assertEqual(digest(value),before);self.assertEqual(digest(result),evaluation_before)

    def test_stale_evaluation_and_partial_export_cleanup(self):
        value=study();result=evaluate(value);value['name']='changed'
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):build_package(value,result,Path(tmp)/'bad')
            result=evaluate(value)
            with patch('study_tools.reporting._pdf',side_effect=OSError('disk full')):
                with self.assertRaises(OSError):build_package(value,result,Path(tmp)/'failed')
            self.assertEqual(list(Path(tmp).iterdir()),[])

    def test_nonempty_blocked_snapshot_is_not_authoritative(self):
        value=study();blocked={'events':[],'turning_events':[],'assessments':[],
            'provenance':{'authoritative':False,'blockers':['selection_missing']}}
        result=evaluate(value,{'snapshot':blocked})
        self.assertIn('authoritative_postgres_snapshot_missing',result['blockers'])
        self.assertEqual(next(row['state'] for row in result['gates'] if row['id']=='study_package'),'blocked')
        self.assertEqual(result['snapshot'],blocked)
        with tempfile.TemporaryDirectory() as tmp:
            manifest=build_package(value,result,Path(tmp)/'blocked')
            self.assertEqual(manifest['source'],'no_authoritative_snapshot')

    def test_empty_authoritative_snapshot_is_valid_zero_record_population(self):
        value=study();snapshot={'events':[],'turning_events':[],'assessments':[],
            'provenance':{'authoritative':True,'transaction':'repeatable_read_read_only'}}
        result=evaluate(value,{'snapshot':snapshot})
        self.assertNotIn('authoritative_postgres_snapshot_missing',result['blockers'])
        self.assertEqual(next(row['state'] for row in result['gates'] if row['id']=='study_package'),'draft')
        with tempfile.TemporaryDirectory() as tmp:
            manifest=build_package(value,result,Path(tmp)/'empty')
            self.assertEqual(manifest['source'],'read_only_postgres_snapshot')
            self.assertEqual(manifest['reconciliation']['passages'],0)
            self.assertFalse(manifest['reconciliation']['coverage_certified'])

    def test_untrusted_nonempty_rows_rejected(self):
        value=study();snapshot=self.snapshot();snapshot['provenance']['authoritative']=False
        with self.assertRaises(ValueError):tables_for(value,evaluate(value,{'snapshot':snapshot}))


class CLITests(unittest.TestCase):
    def test_prepare_validate_evaluate_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            draft=Path(tmp)/'draft.json';out=Path(tmp)/'evaluation.json'
            self.assertEqual(main(['new','--name','Draft','--site','Test','--output',str(draft)]),0)
            self.assertEqual(main(['validate','--input',str(draft)]),0)
            with patch('study_tools.acceptance.inspect_pipeline',return_value={'state':'blocked'}):
                self.assertEqual(main(['evaluate','--input',str(draft),'--output',str(out)]),0)
            with self.assertRaises(FileExistsError):main(['new','--name','Again','--site','Test','--output',str(draft)])

    def test_duplicate_json_keys_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'bad.json';path.write_text('{"x":1,"x":2}')
            with self.assertRaises(ValueError):main(['validate','--input',str(path)])


if __name__=='__main__':unittest.main()
