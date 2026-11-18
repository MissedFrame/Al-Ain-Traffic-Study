"""PG report adapter regressions with real immutable files and no database access."""
from copy import deepcopy
import csv
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from traffic_api.study_api import create_study_router
from traffic_api.study_live_speed import compute_postgresql_speed
from study_tools.acceptance import evaluate_study
from study_tools.contracts import digest
from study_tools.reporting import build_package
from study_tools.spool import SnapshotIntegrityError, SPEED_TIME_BASIS
from study_tools.tests.test_speed_report_spool import (
    speed_row, snapshot, historical_snapshot, expected_summaries,
)


class PostgreSQLSpeedReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name)

    def evaluation(self, study, desc, legacy=None):
        speed=legacy or {'state':'blocked','n':0,'mean_kmh':None,'p85_kmh':None,'samples':[]}
        speed=deepcopy(speed)
        speed['postgresql']=compute_postgresql_speed(study,desc,self.root)
        with patch('study_tools.acceptance.inspect_pipeline',return_value={'state':'blocked'}):
            return evaluate_study(study,self.root,{'snapshot':desc,'speed':speed})

    def test_adapter_returns_only_bounded_separate_population_metadata(self):
        rows=[speed_row(track=i) for i in range(1,4)];study,desc=snapshot(self.root,rows)
        result=compute_postgresql_speed(study,desc,self.root)
        self.assertEqual(result['state'],'exploratory')
        self.assertEqual((result['sample_count'],result['population_count']),(3,1))
        self.assertEqual(set(result),{'state','source','time_basis','sample_count','population_count',
            'summary_table','grouping_columns','percentile_convention','test_only','field_accepted','blockers'})
        self.assertNotIn('mean_kmh',result);self.assertNotIn('p85_kmh',result)
        self.assertNotIn('populations',result)

    def test_empty_unavailable_and_old_not_captured_have_distinct_honest_counts(self):
        study,desc=snapshot(self.root)
        empty=compute_postgresql_speed(study,desc,self.root)
        self.assertEqual((empty['state'],empty['sample_count'],empty['population_count']),('empty',0,0))
        for unavailable in (None,{'provenance':{'authoritative':False,'blockers':['injected_db_unavailable']}}):
            with self.subTest(snapshot=unavailable):
                result=compute_postgresql_speed(study,unavailable,self.root)
                self.assertEqual(result['state'],'blocked');self.assertIsNone(result['sample_count'])
                self.assertIsNone(result['population_count'])
        old,old_desc=historical_snapshot(self.root)
        result=compute_postgresql_speed(old,old_desc,self.root)
        self.assertEqual(result['state'],'not_captured');self.assertIsNone(result['sample_count'])
        self.assertIsNone(result['population_count']);self.assertTrue(result['blockers'])

    def test_evaluate_route_keeps_actual_legacy_samples_separate_from_empty_pg(self):
        study,desc=snapshot(self.root)
        (self.root/'source.jsonl').write_bytes(b'generated source evidence only')
        study['calibrations']=[{'id':'legacy','version':1,'distance_m':10,
            'gate_a':{'start':[.2,0],'end':[.2,1]},'gate_b':{'start':[.8,0],'end':[.8,1]},
            'approved_by':None,'approved_at':None,'reference_ref':None}]
        study['speed_samples']=[{'id':'legacy-only','calibration_id':'legacy','session_id':'legacy-session',
            'source_track_id':1,'source_ref':'source.jsonl','observations':[
                {'at':'2026-11-10T00:00:00+00:00','x':0,'y':.5},
                {'at':'2026-11-10T00:00:10+00:00','x':1,'y':.5}]}]
        # Capture a new immutable empty descriptor bound to this exact modified study.
        from study_tools.spool import SpoolWriter,BASE_RAW_COLUMNS,SPEED_RAW_COLUMNS,SPEED_SUMMARY_COLUMNS,SPEED_GROUP_COLUMNS
        writer=SpoolWriter(self.root,study)
        try:
            for name,columns in BASE_RAW_COLUMNS.items():writer.write(name,columns,[],['id'])
            writer.write('speed_measurements',SPEED_RAW_COLUMNS,[],['id'])
            writer.write('speed_summary',SPEED_SUMMARY_COLUMNS,[],SPEED_GROUP_COLUMNS)
            desc=writer.publish({'authoritative':True,'state':'read_only_snapshot'},[])
        finally:writer.abort()
        app=FastAPI();router=create_study_router(project_root=self.root,require_control=lambda:None)
        app.include_router(router);self.addCleanup(router.study_package_jobs.close)
        with patch('traffic_api.study_api.snapshot_events',return_value=desc), \
             patch('study_tools.acceptance.inspect_pipeline',return_value={'state':'blocked'}), \
             patch('traffic_api.study_api.operational_preflight',return_value={}), \
             TestClient(app,client=('127.0.0.1',50000)) as client:
            self.assertEqual(client.post('/api/studies',json=study).status_code,200)
            response=client.post('/api/studies/'+study['study_id']+'/evaluate',json={})
        self.assertEqual(response.status_code,200,response.text)
        speed=response.json()['evaluation']['speed']
        self.assertEqual(speed['n'],1);self.assertAlmostEqual(speed['mean_kmh'],6)
        self.assertAlmostEqual(speed['p85_kmh'],6)
        self.assertEqual(speed['samples'][0]['id'],'legacy-only')
        self.assertEqual((speed['postgresql']['state'],speed['postgresql']['sample_count']),('empty',0))

    def test_csv_xlsx_bindings_and_exact_summary_match_saved_population(self):
        from fractions import Fraction
        rows=[speed_row(track=i,step=step) for i,step in enumerate((1,Fraction(1,2),Fraction(1,4)),1)]
        study,desc=snapshot(self.root,rows);evaluation=self.evaluation(study,desc)
        destination=self.root/'report';manifest=build_package(study,evaluation,destination,project_root=self.root,sheet_row_limit=2)
        self.assertEqual(manifest['reconciliation']['postgresql_speed']['sample_count'],3)
        workbook=load_workbook(destination/'study.xlsx',read_only=True)
        try:
            collected={}
            for name in ('raw_speed_measurements','speed_summary','speed_status'):
                table=next(t for t in manifest['tables'] if t['name']==name);collected[name]=[]
                for part in table['parts']:
                    with (destination/part['name']).open(encoding='utf-8-sig',newline='') as handle:
                        csv_rows=list(csv.DictReader(handle))
                    sheet=iter(workbook[part['sheet']].values);headers=next(sheet)
                    xlsx_rows=[dict(zip(headers,row)) for row in sheet]
                    self.assertEqual(len(csv_rows),len(xlsx_rows))
                    for csv_row,xlsx_row in zip(csv_rows,xlsx_rows):
                        for key in ('time_basis','snapshot_id','snapshot_sha256','input_sha256',
                                    'selection_start_inclusive','selection_end_exclusive'):
                            self.assertEqual(csv_row[key],str(xlsx_row[key]))
                        self.assertEqual(csv_row['time_basis'],SPEED_TIME_BASIS)
                        self.assertEqual(csv_row['snapshot_sha256'],desc['manifest_sha256'])
                        self.assertEqual(csv_row['input_sha256'],digest(study))
                    collected[name].extend(csv_rows)
            self.assertEqual({r['id'] for r in collected['raw_speed_measurements']},{r['id'] for r in rows})
            summary,=collected['speed_summary'];self.assertEqual(int(summary['sample_count']),3)
            self.assertAlmostEqual(float(summary['mean_kmh']),42)
            self.assertAlmostEqual(float(summary['p85_kmh']),61.2)
            status,=collected['speed_status'];self.assertEqual(status['state'],'exploratory')
            legacy=next(t for t in manifest['tables'] if t['name']=='speed_results')
            with (destination/legacy['parts'][0]['name']).open(encoding='utf-8-sig',newline='') as handle:
                self.assertNotIn('postgresql',{r['metric'] for r in csv.DictReader(handle)})
        finally:workbook.close()

    def test_forged_evaluation_counts_or_time_basis_fail_atomic_publication(self):
        study,desc=snapshot(self.root,[speed_row()]);evaluation=self.evaluation(study,desc)
        for key,value in (('sample_count',2),('population_count',2),('time_basis','source_pts')):
            with self.subTest(key=key):
                forged=deepcopy(evaluation);forged['speed']['postgresql'][key]=value
                with self.assertRaisesRegex(SnapshotIntegrityError,'disagrees'):
                    build_package(study,forged,self.root/'forged',project_root=self.root)
                self.assertFalse((self.root/'forged').exists());self.assertFalse(list(self.root.glob('.study-package-*')))

    def test_hash_valid_incorrect_summary_fails_adapter_and_export_without_publication(self):
        row=speed_row();summary=expected_summaries([row]);summary[0]['p85_kmh']=19.
        study,desc=snapshot(self.root,[row],summary)
        with self.assertRaisesRegex(SnapshotIntegrityError,'reconcile'):
            compute_postgresql_speed(study,desc,self.root)
        with patch('study_tools.acceptance.inspect_pipeline',return_value={'state':'blocked'}):
            evaluation=evaluate_study(study,self.root,{'snapshot':desc})
        with self.assertRaisesRegex(SnapshotIntegrityError,'reconcile'):
            build_package(study,evaluation,self.root/'bad-summary',project_root=self.root)
        self.assertFalse((self.root/'bad-summary').exists());self.assertFalse(list(self.root.glob('.study-package-*')))

    def test_many_groups_keep_metadata_bounded_and_all_summary_rows(self):
        rows=[speed_row(session=str(UUID(int=1000+i))) for i in range(128)]
        self.assertGreater(len(json.dumps(expected_summaries(rows))),32767)
        study,desc=snapshot(self.root,rows);evaluation=self.evaluation(study,desc)
        metadata=evaluation['speed']['postgresql']
        self.assertEqual(metadata['population_count'],128);self.assertLess(len(json.dumps(metadata)),2000)
        manifest=build_package(study,evaluation,self.root/'many',project_root=self.root,sheet_row_limit=64)
        table=next(t for t in manifest['tables'] if t['name']=='speed_summary')
        self.assertEqual(table['source_rows'],128);self.assertEqual(len(table['parts']),2)
        summaries=[]
        for part in table['parts']:
            with (self.root/'many'/part['name']).open(encoding='utf-8-sig',newline='') as handle:
                summaries.extend(csv.DictReader(handle))
        self.assertEqual(len(summaries),128);self.assertEqual({r['session_id'] for r in summaries},{r['session_id'] for r in rows})

    def test_historical_export_preserves_original_snapshot_and_unknown_speed(self):
        study,desc=historical_snapshot(self.root);path=self.root/desc['manifest_ref'];before=path.read_bytes()
        evaluation=self.evaluation(study,desc)
        manifest=build_package(study,evaluation,self.root/'historical',project_root=self.root)
        self.assertEqual(path.read_bytes(),before)
        self.assertEqual(manifest['snapshot_sha256'],desc['manifest_sha256'])
        self.assertEqual(manifest['reconciliation']['postgresql_speed']['state'],'not_captured')
        self.assertIsNone(manifest['reconciliation']['postgresql_speed']['sample_count'])
        self.assertEqual((self.root/'historical'/'snapshot-manifest.json').read_bytes(),before)


if __name__=='__main__':unittest.main()
