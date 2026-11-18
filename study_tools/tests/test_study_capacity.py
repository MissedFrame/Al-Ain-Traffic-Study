"""Generated fixtures exercise storage/export mechanics; never field evidence."""
import copy
import csv
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID

from openpyxl import load_workbook
from study_tools.contracts import new_study, digest, canonical
from study_tools.acceptance import evaluate_study
from study_tools.reporting import build_package, EXCEL_DATA_ROWS
from study_tools.spool import SpoolWriter, SpoolReader, RAW_COLUMNS, BASE_RAW_COLUMNS, file_hash


def generated(root,n=3):
    study=new_study('Generated capacity mechanics ONLY','No field acceptance')
    study['data_kind']='synthetic';study['readiness_request']=None
    camera=str(UUID(int=100));study['source_selection']={'camera_ids':[camera],'start':'2026-11-10T00:00:00Z','end':'2026-11-11T00:00:00Z'}
    writer=SpoolWriter(root,study)
    def rows(kind):
        for i in range(1,n+1):
            row=dict.fromkeys(RAW_COLUMNS[kind]);row.update(id=str(UUID(int=i)),session_id=str(UUID(int=101)),camera_id=camera,
                source_track_id=i,study_class=None)
            if kind!='assessments':
                row.update(track_id=str(UUID(int=102)),occurred_at='2026-11-10T01:01:01Z',observed_label='=car')
                if kind=='events':row.update(line_id=str(UUID(int=103)),context_sha256='a'*64,line_version=1,line_config_sha256='b'*64,direction='negative_to_positive')
                else:row.update(configuration_id=str(UUID(int=104)),exited_at='2026-11-10T01:01:02Z',route='north:through:south',from_approach='north',to_approach='south',turn='through',config_sha256='a'*64)
            else:row.update(assessment_status='unknown',completed_at='2026-11-10T01:01:02Z',payload_sha256='a'*64)
            yield row
    for kind in BASE_RAW_COLUMNS:writer.write(kind,BASE_RAW_COLUMNS[kind],rows(kind),['id'])
    snapshot=writer.publish({'state':'read_only_snapshot','authoritative':True,'transaction':'repeatable_read_read_only',
        'selection':study['source_selection'],'coverage_acceptance':'not_established_by_frame_buckets','study_class_release_accepted':False},[])
    evaluation=evaluate_study(study,root,{'snapshot':snapshot})
    return study,evaluation


class CapacityTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name)

    def test_shards_exact_boundary_plus_one_empty_and_complete_workbook(self):
        self.assertEqual(EXCEL_DATA_ROWS,1048575)
        for n in (0,2,3):
            study,evaluation=generated(self.root,n)
            manifest=build_package(study,evaluation,self.root/f'package{n}',project_root=self.root,sheet_row_limit=2)
            self.assertEqual(manifest['reconciliation']['passages'],n)
            self.assertEqual(manifest['reconciliation']['class_total'],n)
            wb=load_workbook(self.root/f'package{n}'/'study.xlsx',read_only=True)
            try:
                for table in manifest['tables']:
                    self.assertEqual(sum(part['rows'] for part in table['parts']),table['source_rows'])
                    self.assertEqual(sum(sum(1 for _ in wb[part['sheet']].rows)-1 for part in table['parts']),table['source_rows'])
                    for part in table['parts']:
                        self.assertLessEqual(part['rows'],2)
                        with (self.root/f'package{n}'/part['name']).open(encoding='utf-8-sig',newline='') as handle:
                            rows=list(csv.DictReader(handle));self.assertEqual(len(rows),part['rows'])
                            if table['name']=='raw_passages' and rows:self.assertEqual(rows[0]['observed_label'],"'=car")
            finally:wb.close()
            with self.assertRaises(FileExistsError):build_package(study,evaluation,self.root/f'package{n}',project_root=self.root)

    def test_stale_binding_traversal_missing_tamper_append_partial_fail_closed(self):
        study,evaluation=generated(self.root)
        original=copy.deepcopy(evaluation);desc=evaluation['snapshot'];directory=(self.root/desc['manifest_ref']).parent
        for mutation in ('binding','traversal','missing','tamper','append','partial'):
            value=copy.deepcopy(original);path=directory/'events.jsonl';before=path.read_bytes()
            if mutation=='binding':value['snapshot']['revision']+=1
            elif mutation=='traversal':value['snapshot']['manifest_ref']='../manifest.json'
            elif mutation=='missing':path.unlink()
            elif mutation=='tamper':path.write_bytes(before.replace(b'=car',b'=bus'))
            elif mutation=='append':path.write_bytes(before+before[:before.index(b'\n')+1])
            else:path.write_bytes(before[:-1])
            with self.assertRaises((ValueError,FileNotFoundError)):
                build_package(study,value,self.root/mutation,project_root=self.root)
            self.assertFalse((self.root/mutation).exists());self.assertFalse(list(self.root.glob('.study-package-*')))
            path.write_bytes(before)
        with self.assertRaisesRegex(ValueError,'Trusted project root'):build_package(study,original,self.root/'no-root')

    def test_duplicate_order_and_oversized_cell_rejected(self):
        study,evaluation=generated(self.root,2);reader=SpoolReader(self.root,study,evaluation['snapshot'])
        rows=list(reader.rows('events'))
        writer=SpoolWriter(self.root,study)
        try:
            with self.assertRaisesRegex(ValueError,'order conflict'):
                writer.write('events',RAW_COLUMNS['events'],[rows[0],rows[0]],['id'])
        finally:writer.abort()
        from study_tools.reporting import spreadsheet_safe
        with self.assertRaisesRegex(ValueError,'32767'):spreadsheet_safe('a'*32768)

    def test_same_bucket_keeps_camera_line_revision_context_and_direction_groups(self):
        from study_tools.spool import Summaries
        study,evaluation=generated(self.root,1);row=next(SpoolReader(self.root,study,evaluation['snapshot']).rows('events'))
        summary=Summaries(self.root/'grouping.sqlite',study['timezone'])
        try:
            variants=[row,{**row,'camera_id':str(UUID(int=200))},{**row,'line_id':str(UUID(int=201))},
                {**row,'line_version':2,'line_config_sha256':'c'*64},{**row,'direction':'positive_to_negative'},
                {**row,'context_sha256':'d'*64}]
            for event in variants:summary.event(event)
            rows=list(summary.volume_rows());self.assertEqual(len(rows),18)
            self.assertEqual(summary.volume_totals(),dict.fromkeys(('15','60','1440'),6))
            self.assertEqual(len(list(summary.source_rows())),6)
            for minutes in (15,60,1440):
                groups=[item for item in rows if item['interval_minutes']==minutes]
                self.assertEqual(len({item['source_group'] for item in groups}),6)
                self.assertEqual({item['observed_passages'] for item in groups},{1})
        finally:summary.close()

    def test_disk_write_and_rename_failures_leave_prior_snapshot_and_package(self):
        study,evaluation=generated(self.root)
        manifest_path=self.root/evaluation['snapshot']['manifest_ref'];original=file_hash(manifest_path)
        for target in ('study_tools.reporting.disk_preflight','study_tools.reporting.csv.writer','study_tools.reporting.os.rename'):
            with patch(target,side_effect=OSError('injected storage failure')):
                with self.assertRaises(OSError):build_package(study,evaluation,self.root/'failed',project_root=self.root)
            self.assertFalse((self.root/'failed').exists());self.assertFalse(list(self.root.glob('.study-package-*')))
            self.assertEqual(file_hash(manifest_path),original)

    def test_cooperative_cancel_after_pdf_prevents_atomic_publication(self):
        from threading import Event
        from study_tools.spool import cancellation_scope
        from study_tools.reporting import _pdf
        study,evaluation=generated(self.root);cancel=Event()
        def finish_pdf_then_cancel(*args,**kwargs):
            _pdf(*args,**kwargs);cancel.set()
        with cancellation_scope(cancel),patch('study_tools.reporting._pdf',side_effect=finish_pdf_then_cancel):
            with self.assertRaises(InterruptedError):build_package(study,evaluation,self.root/'cancelled',project_root=self.root)
        self.assertFalse((self.root/'cancelled').exists());self.assertFalse(list(self.root.glob('.study-package-*')))
        self.assertTrue((self.root/evaluation['snapshot']['manifest_ref']).is_file())

    def test_six_outputs_resolve_every_shard_and_keep_single_file_compatibility(self):
        for n in (2,3):
            study=new_study('Generated alias mechanics ONLY','No field acceptance');study['readiness_request']=None
            events=[{'id':str(i),'occurred_at':'2026-11-10T01:01:01Z','study_class':code} for i,code in enumerate(('LV','MV','HV')[:n])]
            evaluation=evaluate_study(study,self.root,{'snapshot':{'events':events,'turning_events':[],'assessments':[],
                'provenance':{'authoritative':True}},'speed':dict(list({'n':None,'mean_kmh':None,'p85_kmh':None}.items())[:n])})
            destination=self.root/f'aliases-{n}';manifest=build_package(study,evaluation,destination,sheet_row_limit=2)
            self.assertFalse(manifest['field_acceptance']);self.assertEqual(manifest['reconciliation']['passages'],n)
            self.assertEqual(manifest['reconciliation']['volume_totals_by_interval'],dict.fromkeys(('15','60','1440'),n))
            inventory={row['name']:row for row in manifest['files']}
            for logical,table_name in [('volume_tables','volumes'),('class_summary','class_summary'),('speed_results','speed_results')]:
                table=next(row for row in manifest['tables'] if row['name']==table_name)
                expected=[part['name'] for part in table['parts']];target=manifest['six_outputs'][logical]
                self.assertEqual(target,expected[0] if len(expected)==1 else expected)
                actual=0
                for name in ([target] if type(target) is str else target):
                    self.assertIn(name,inventory);self.assertEqual(file_hash(destination/name),inventory[name]['sha256'])
                    self.assertEqual((destination/name).stat().st_size,inventory[name]['bytes'])
                    with (destination/name).open(encoding='utf-8-sig',newline='') as handle:actual+=sum(1 for _ in csv.DictReader(handle))
                self.assertEqual(actual,table['source_rows'])
            self.assertEqual(manifest['six_outputs']['volume_tables'],['volumes-0001.csv','volumes-0002.csv'])
            if n==2:self.assertEqual(manifest['six_outputs']['class_summary'],'class_summary.csv')
            else:self.assertEqual(manifest['six_outputs']['class_summary'],['class_summary-0001.csv','class_summary-0002.csv'])
            for target in manifest['six_outputs'].values():
                for name in ([target] if type(target) is str else target):self.assertTrue((destination/name).is_file())

    def test_pdf_utc_source_window_converts_offsets_without_mutating_inputs(self):
        from reportlab.platypus import Paragraph
        study=new_study('Generated UTC presentation ONLY','No field evidence');study['readiness_request']=None
        study['source_selection'].update(start='2026-11-10T08:00:00+04:00',end='2026-11-10T08:00:12.886875+04:00')
        evaluation=evaluate_study(study,self.root);study_before=digest(study);evaluation_before=digest(evaluation);text=[]
        def capture(value,*args,**kwargs):
            text.append(value);return Paragraph(value,*args,**kwargs)
        with patch('reportlab.platypus.Paragraph',side_effect=capture):
            manifest=build_package(study,evaluation,self.root/'utc')
        self.assertIn('Source window (UTC): 2026-11-10T04:00:00+00:00 to 2026-11-10T04:00:12.886875+00:00',text)
        self.assertFalse(manifest['field_acceptance']);self.assertEqual(digest(study),study_before);self.assertEqual(digest(evaluation),evaluation_before)
        self.assertTrue((self.root/'utc'/'report.pdf').is_file())


if __name__=='__main__':unittest.main()
