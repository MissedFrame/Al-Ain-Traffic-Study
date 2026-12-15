"""Independent retained prototype report goldens; synthetic, not PG/field evidence."""
from copy import deepcopy
import csv
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID

from openpyxl import load_workbook
from study_tools.contracts import canonical, digest, new_study, validate_study
from study_tools.acceptance import evaluate_study
from study_tools.reporting import build_package
from study_tools.spool import BASE_RAW_COLUMNS, SpoolWriter, SpoolReader, SnapshotIntegrityError
from study_tools.prototype_reports import (
    OPERATOR_REVIEW_COLUMNS, REVIEW_SELECTION_COLUMNS, PROTOTYPE_SNAPSHOT_TABLES,
    PrototypeTables, review_selection_sha256, validate_profile, validate_narrative,
)


def uid(number):
    return str(UUID(int=number))


def literal_cut(rows):
    # Contract oracle: exact canonical JSON object plus LF, ordered by track UUID.
    return hashlib.sha256(b''.join(json.dumps(row,sort_keys=True,separators=(',',':'),
        ensure_ascii=False,allow_nan=False).encode('utf-8')+b'\n' for row in rows)).hexdigest()


def prototype_fixture(*, corrected=False, repeated=False, reason='Synthetic review only', saved=True):
    study=new_study('Synthetic prototype ONLY','No field or classifier qualification','Asia/Dubai',uid(20000))
    study.update(schema_version=3,data_kind='synthetic',readiness_request=None,revision=2 if corrected else 1,
        source_selection=dict(camera_ids=[uid(20001)],start='2026-11-09T08:00:00Z',end='2026-11-10T08:00:00Z'),
        day_comparison=dict(schema_version=1,weekday_iso_days=[1,2,3,4,5],weekend_iso_days=[6,7],excluded_local_dates=[]),
        prototype_profile=dict(version=1,profile='review_assisted_prototype',run_id=uid(20002),
            run_manifest_sha256='a'*64,expected_review_selection_sha256=None),
        narrative=dict(version=1,methodology='Literal <b>not markup</b> & synthetic rows\nSecond line',
            findings='=SUM(1,2)\nUnicode café',recommendations='',actor='Synthetic report fixture',entry_origin='synthetic_fixture'))
    run=dict(version=1,run_id=uid(20002),run_manifest_sha256='a'*64,final_status_sha256='b'*64,
        camera_id=uid(20001),session_id=uid(20003),input_id='synthetic-report',input_sha256='c'*64,
        model_id=uid(20004),model_sha256='d'*64,config_sha256='e'*64,origin='2026-11-09T08:00:00Z',
        origin_kind='test',source_epoch='synthetic-report',first_pts=900000,time_base_num=1,time_base_den=90000,
        observed_start='2026-11-09T08:00:02Z',observed_end='2026-11-09T08:45:01Z',
        processed_frames=12,accepted_frames=12,rejected_frames=0,persisted_passages=12,persisted_turns=3,
        state='completed',drain_state='drained',retention=None,test_only=True,field_accepted=False)
    # These independent literal answers are not computed by report code.
    classes=['LV','LV','LV','LV','LV','MV','MV','HV','MC',None,None,None]
    track_numbers=list(range(1,13))
    if repeated: track_numbers[1]=1  # Two passage occurrences share one review identity.
    if corrected:
        classes[0]='MV'
        if repeated: classes[1]='MV'
    selections=[];reviews=[]
    for index in sorted(set(track_numbers)):
        classification=classes[index-1]
        reviewed=index<=10
        revision=2 if corrected and index==1 else 1
        operation=uid(22000+index+(100 if revision==2 else 0)) if reviewed else None
        selection=dict(track_id=uid(21000+index),camera_id=run['camera_id'],session_id=run['session_id'],
            source_track_id=index,operation_id=operation,review_revision=revision if reviewed else None,
            study_class=classification,status=('assigned' if classification else 'unresolved') if reviewed else 'unreviewed')
        selections.append(selection)
        if reviewed:
            target=dict(track_id=selection['track_id'],camera_id=run['camera_id'],session_id=run['session_id'],
                source_track_id=index,detector_model_id=run['model_id'])
            request=dict(schema_version=1,operation_id=operation,expected_revision=revision-1,
                target_identity_sha256=digest(target),study_class=classification,actor='Synthetic report fixture',
                entry_origin='synthetic_fixture',reason=reason)
            reviews.append(dict(operation_id=operation,track_id=selection['track_id'],review_revision=revision,
                schema_version=1,canonical_request_sha256=digest(dict(track_id=selection['track_id'],**request)),
                target_identity=target,target_identity_sha256=digest(target),study_class=classification,
                status=selection['status'],actor=request['actor'],entry_origin=request['entry_origin'],reason=reason,
                recorded_at='2026-11-10T09:00:00.000000Z',observed_label='car',test_only=True,field_accepted=False))
    cut=literal_cut(selections)
    if saved: study['prototype_profile']['expected_review_selection_sha256']=cut
    events=[]
    # Quarter-hour occurrence counts 2,3,4,3; no coverage of the following missing date.
    stamps=['08:00:02']*2+['08:15:01']*3+['08:30:01']*4+['08:45:01']*3
    for index,(number,classification,stamp) in enumerate(zip(track_numbers,classes,stamps),1):
        row=dict.fromkeys(BASE_RAW_COLUMNS['events'])
        row.update(id=uid(23000+index),occurred_at='2026-11-09T'+stamp+'Z',session_id=run['session_id'],
            camera_id=run['camera_id'],track_id=uid(21000+number),line_id=uid(20005),source_track_id=number,
            direction='negative_to_positive',line_version=1,line_config_sha256='f'*64,
            context_sha256='e'*64,observed_label='car',study_class=classification)
        events.append(row)
    turns=[]
    for index,(number,turn,destination) in enumerate(((1,'left','east'),(6,'through','south'),(10,'right','west')),1):
        chosen=next(row for row in selections if row['source_track_id']==number)
        row=dict.fromkeys(BASE_RAW_COLUMNS['turning_events'])
        row.update(id=uid(24000+index),occurred_at='2026-11-09T08:00:02Z',exited_at='2026-11-09T08:00:04Z',
            session_id=run['session_id'],camera_id=run['camera_id'],track_id=chosen['track_id'],source_track_id=number,
            configuration_id=uid(20006),route='north:'+turn+':'+destination,from_approach='north',to_approach=destination,
            turn=turn,observed_label='car',study_class=chosen['study_class'],config_sha256='e'*64)
        turns.append(row)
    assessment=dict(id=uid(25000),session_id=run['session_id'],camera_id=run['camera_id'],source_track_id=12,
        assessment_status='classified',study_class='HV',payload_sha256='9'*64,completed_at='2026-11-09T08:50:00Z',
        bundle_id='synthetic-not-accepted',taxonomy_version='test-only')
    populations=dict(events=events,turning_events=turns,assessments=[assessment],operator_reviews=reviews,
        review_selections=selections)
    return study,run,populations


def write_snapshot(root,study,run,populations):
    writer=SpoolWriter(root,study,schema_version=5)
    raw={**BASE_RAW_COLUMNS,'operator_reviews':OPERATOR_REVIEW_COLUMNS,'review_selections':REVIEW_SELECTION_COLUMNS}
    try:
        for name in PROTOTYPE_SNAPSHOT_TABLES:
            columns=raw.get(name,['id'])
            order=['track_id'] if name in ('operator_reviews','review_selections') else ['id']
            rows=populations.get(name,[])
            writer.write(name,columns,sorted(rows,key=lambda row:tuple(row[key] for key in order)),order)
        return writer.publish(dict(state='read_only_snapshot',authoritative=True,transaction='repeatable_read_read_only',
            selection=deepcopy(study['source_selection']),run=deepcopy(run),profile_sha256=digest(study['prototype_profile']),
            narrative_sha256=digest(study['narrative']),review_selection_sha256=literal_cut(populations['review_selections']),
            synthetic=True,scope='Generated contract fixture; not PG, model output or field observation'),[])
    finally:
        writer.abort()


def read_csv(package,manifest,name):
    table=next(row for row in manifest['tables'] if row['name']==name)
    rows=[]
    for part in table['parts']:
        with (package/part['name']).open(encoding='utf-8-sig',newline='') as stream:
            rows.extend(csv.DictReader(stream))
    return rows


class PrototypeWorkflowReportTests(unittest.TestCase):
    def setUp(self):
        self.temporary=tempfile.TemporaryDirectory(prefix='prototype-report-contract-')
        self.addCleanup(self.temporary.cleanup)
        self.root=Path(self.temporary.name)

    def capture(self,**kwargs):
        study,run,populations=prototype_fixture(**kwargs)
        snapshot=write_snapshot(self.root,study,run,populations)
        return study,run,populations,snapshot

    def evaluate(self,study,snapshot):
        return evaluate_study(study,self.root,derived={'snapshot':snapshot})

    def test_literal_passage_class_turn_and_partial_day_goldens(self):
        study,run,rows,snapshot=self.capture()
        evaluation=self.evaluate(study,snapshot)
        self.assertEqual(evaluation['summary'],dict(passages=12,turning_occurrences=3,
            class_counts=dict(LV=5,MV=2,HV=1,MC=1,UNKNOWN=3)))
        self.assertEqual(evaluation['review_selection_sha256'],literal_cut(rows['review_selections']))
        self.assertEqual(snapshot['counts'],dict(events=12,turning_events=3,assessments=1,operator_reviews=10,review_selections=12))
        self.assertEqual(evaluation['state'],'prototype_draft');self.assertFalse(evaluation['field_acceptance'])
        self.assertNotIn('speed',evaluation)
        with PrototypeTables(self.root,study,snapshot) as tables:
            classes={row['study_class']:row for row in tables.rows('class_summary')}
            self.assertEqual(classes['LV']['operator_entry'],0)
            self.assertEqual(classes['LV']['synthetic_fixture'],5)
            self.assertEqual(classes['UNKNOWN']['unreviewed'],2)
            self.assertEqual({row['entry_origin'] for row in tables.rows('raw_passages')},
                             {'synthetic_fixture','unreviewed'})
            volumes=[row for row in tables.rows('volumes') if row['interval_minutes']==15]
            self.assertEqual([row['observed_passages'] for row in volumes],[2,3,4,3])
            self.assertTrue(all(row['coverage']=='not_certified' for row in volumes))
            self.assertEqual({row['route']:row['observed_turning_events'] for row in tables.rows('turning_summary')},
                {'north:left:east':1,'north:through:south':1,'north:right:west':1})
            daily=list(tables.rows('comparison_daily'))
            self.assertEqual([(row['local_date'],row['observed_passages']) for row in daily],[('2026-11-09',12)])
            self.assertTrue(daily[0]['selection_boundary_partial'])
            summaries={row['day_kind']:row for row in tables.rows('comparison_summary')}
            self.assertEqual((summaries['weekday']['contributing_date_count'],summaries['weekday']['mean_observed_passages_per_contributing_date']),(1,12))
            self.assertEqual(summaries['weekend']['contributing_date_count'],0)
            self.assertIsNone(summaries['weekend']['mean_observed_passages_per_contributing_date'])
            self.assertEqual(summaries['weekday']['unrepresented_local_dates'],['2026-11-10'])
            self.assertIsNone(summaries['weekday']['verified_full_day_count'])
            self.assertTrue(all(row['status']=='no_candidate' for row in tables.rows('peak_eligibility')))
            self.assertNotIn('speed_measurements',tables.table_names)
            self.assertNotIn('direction_summary',tables.table_names)
        self.assertIn('north:left:east',evaluation['turning_diagram_svg'])

    def test_one_track_review_changes_every_own_occurrence_without_multiplication(self):
        answers=[]
        for corrected in (False,True):
            study,run,rows,snapshot=self.capture(corrected=corrected,repeated=True)
            result=self.evaluate(study,snapshot)
            answers.append(result['summary']['class_counts'])
            self.assertEqual((result['summary']['passages'],result['summary']['turning_occurrences']),(12,3))
            self.assertEqual(snapshot['counts']['review_selections'],11)
            self.assertEqual(snapshot['counts']['operator_reviews'],9)
        self.assertEqual(answers,[dict(LV=5,MV=2,HV=1,MC=1,UNKNOWN=3),dict(LV=3,MV=4,HV=1,MC=1,UNKNOWN=3)])

    def test_import_with_unconfigured_movement_keeps_track_reviews_in_every_export(self):
        from reportlab.platypus import Paragraph
        study, run, populations = prototype_fixture()
        run.update(input_id='import-'+UUID(int=29990).hex, persisted_passages=0, persisted_turns=0)
        populations.update(events=[], turning_events=[], assessments=[])
        snapshot = write_snapshot(self.root, study, run, populations)
        evaluation = self.evaluate(study, snapshot)
        self.assertEqual(evaluation['summary'], {
            'passages': None, 'turning_occurrences': None,
            'class_counts': dict.fromkeys(('LV','MV','HV','MC','UNKNOWN')),
            'coverage_state': 'unconfigured', 'selected_tracks': 12, 'reviewed_tracks': 10,
        })
        self.assertEqual(evaluation['review_selection_sha256'], literal_cut(populations['review_selections']))
        self.assertIn('Turning movements unavailable', evaluation['turning_diagram_svg'])
        self.assertNotIn('data-route=', evaluation['turning_diagram_svg'])
        previews = {table['name']:table for table in evaluation['tables']}
        for name in ('volumes','turning_summary','turning_class_summary','comparison_status'):
            self.assertEqual(previews[name]['rows'][0][previews[name]['columns'].index('status')], 'unavailable')
        package = self.root/'imported-package'
        with patch('reportlab.platypus.Paragraph', wraps=Paragraph) as paragraphs:
            manifest = build_package(study, evaluation, package, project_root=self.root, sheet_row_limit=2)
        self.verify_package(package, manifest)
        texts = [str(call.args[0]) for call in paragraphs.call_args_list if call.args]
        self.assertTrue(any('counts are unavailable' in text for text in texts))
        self.assertTrue(any('Selected tracks 12' in text for text in texts))
        self.assertFalse(any('Selected passage occurrences:' in text for text in texts))
        self.assertEqual(manifest['run']['input_id'], run['input_id'])
        self.assertEqual(manifest['reconciliation'], evaluation['summary'])
        class_summary = next(table for table in manifest['tables'] if table['name'] == 'class_summary')
        self.assertEqual(class_summary['source_table'], 'review_selections')
        self.assertEqual(class_summary['source_population_rows'], 12)
        self.assertEqual(class_summary['source_sha256'], literal_cut(populations['review_selections']))
        self.assertEqual(class_summary['source_rows'], 5)
        tail = class_summary['parts'][-1]
        self.assertEqual(tail, {'name':'class_summary-0003.csv','sheet':'class_summary_0003',
            'rows':1,'xlsx_data_rows':1})
        with (package/tail['name']).open(encoding='utf-8-sig', newline='') as stream:
            tail_rows = list(csv.DictReader(stream))
        self.assertEqual([row['study_class'] for row in tail_rows], ['UNKNOWN'])
        rows = {row['study_class']:row for row in read_csv(package, manifest, 'class_summary')}
        self.assertEqual((rows['LV']['selected_tracks'],rows['LV']['reviewed_tracks']), ('5','5'))
        self.assertEqual((rows['UNKNOWN']['selected_tracks'],rows['UNKNOWN']['reviewed_tracks']), ('3','1'))
        self.assertTrue(all(row['observed_passages']=='' for row in rows.values()))
        for name in ('volumes','turning_summary'):
            self.assertEqual(read_csv(package, manifest, name)[0]['status'], 'unavailable')
        self.assertEqual(len(read_csv(package, manifest, 'operator_reviews')), 10)
        self.assertEqual(read_csv(package, manifest, 'raw_passages'), [])

    def test_import_rejects_claimed_or_retained_movement(self):
        study, run, populations = prototype_fixture()
        run['input_id'] = 'import-'+UUID(int=29991).hex
        with self.assertRaisesRegex(ValueError, 'without geometry'):
            write_snapshot(self.root, study, run, populations)
        run.update(persisted_passages=0, persisted_turns=0)
        snapshot = write_snapshot(self.root, study, run, populations)
        with self.assertRaisesRegex(SnapshotIntegrityError, 'retained movement evidence'):
            self.evaluate(study, snapshot)

    def test_legacy_import_prefixed_alias_keeps_configured_movement_counts(self):
        study, run, populations = prototype_fixture()
        run['input_id'] = 'import-recorder-archive'
        snapshot = write_snapshot(self.root, study, run, populations)
        summary = self.evaluate(study, snapshot)['summary']
        self.assertEqual((summary['passages'], summary['turning_occurrences']), (12, 3))
        self.assertNotIn('coverage_state', summary)

    def test_preview_null_cut_is_allowed_but_package_requires_saved_exact_cut(self):
        study,run,rows,snapshot=self.capture(saved=False)
        evaluation=self.evaluate(study,snapshot)
        self.assertEqual(evaluation['review_selection_sha256'],literal_cut(rows['review_selections']))
        with self.assertRaisesRegex(SnapshotIntegrityError,'Save.*review cut'):
            build_package(study,evaluation,self.root/'null-cut-package',project_root=self.root)
        self.assertFalse((self.root/'null-cut-package').exists())
        study['prototype_profile']['expected_review_selection_sha256']='0'*64
        with self.assertRaisesRegex(ValueError,'review cut changed'):
            write_snapshot(self.root,study,run,rows)

    def test_retained_review_identity_class_and_bytes_cannot_silently_diverge(self):
        for mutation in ('identity','class','orphan','bytes'):
            with self.subTest(mutation=mutation):
                study,run,rows=prototype_fixture()
                if mutation=='identity':
                    target=rows['operator_reviews'][0]['target_identity']
                    target['detector_model_id']=uid(29999)
                    rows['operator_reviews'][0]['target_identity_sha256']=digest(target)
                elif mutation=='class': rows['events'][0]['study_class']='MV'
                elif mutation=='orphan': rows['events'].pop(1)  # Track2 has no turning occurrence.
                snapshot=write_snapshot(self.root,study,run,rows)
                if mutation=='bytes':
                    path=(self.root/snapshot['manifest_ref']).parent/'events.jsonl'
                    path.write_bytes(path.read_bytes().replace(b'"car"',b'"bus"',1))
                with self.assertRaises(SnapshotIntegrityError): self.evaluate(study,snapshot)

    def verify_package(self,package,manifest):
        self.assertEqual((manifest['schema_version'],manifest['report_type']),(2,'review_assisted_prototype'))
        self.assertEqual(set(manifest['prototype_outputs']),{'counts','classes','turns','turning_diagram','peaks','day_comparison','coverage','narrative','pdf','editable'})
        self.assertNotIn('speed_outputs',manifest);self.assertNotIn('six_outputs',manifest)
        for entry in manifest['files']:
            payload=(package/entry['name']).read_bytes()
            self.assertEqual((len(payload),hashlib.sha256(payload).hexdigest()),(entry['bytes'],entry['sha256']))
        workbook=load_workbook(package/'study.xlsx',read_only=True,data_only=False)
        try:
            for table in manifest['tables']:
                total=0
                for part in table['parts']:
                    with (package/part['name']).open(encoding='utf-8-sig',newline='') as stream:
                        csv_rows=list(csv.reader(stream))
                    excel_rows=list(workbook[part['sheet']].values)
                    self.assertEqual(csv_rows[0],list(excel_rows[0]))
                    self.assertEqual(len(csv_rows)-1,part['rows'])
                    self.assertEqual(len(excel_rows)-1,part['xlsx_data_rows'])
                    # Spreadsheet readers may normalize 12.0 to integer12; preserve text exactly.
                    from decimal import Decimal
                    for csv_record,excel_record in zip(csv_rows[1:],excel_rows[1:]):
                        self.assertEqual(len(csv_record),len(excel_record))
                        for csv_value,excel_value in zip(csv_record,excel_record):
                            if type(excel_value) in (int,float):
                                self.assertEqual(Decimal(csv_value),Decimal(str(excel_value)))
                            else:self.assertEqual(csv_value,'' if excel_value is None else str(excel_value))
                    total+=part['rows']
                self.assertEqual(total,table['source_rows'])
                self.assertIn('review_selection_sha256',table['columns'])
                for row in read_csv(package,manifest,table['name']):
                    self.assertEqual(row['review_selection_sha256'],manifest['review_selection_sha256'])
        finally: workbook.close()
        self.assertTrue((package/'report.pdf').read_bytes().startswith(b'%PDF-'))

    def test_old_new_exports_reopen_complete_shards_and_preserve_frozen_history(self):
        from reportlab.platypus import Paragraph
        old_study,run,rows,old_snapshot=self.capture()
        old_evaluation=self.evaluate(old_study,old_snapshot)
        old_package=self.root/'old-package'
        with patch('reportlab.platypus.Paragraph',wraps=Paragraph) as paragraphs:
            old_manifest=build_package(old_study,old_evaluation,old_package,project_root=self.root,sheet_row_limit=2)
        texts=[str(call.args[0]) for call in paragraphs.call_args_list if call.args]
        self.assertTrue(any('Literal &lt;b&gt;not markup&lt;/b&gt; &amp;' in text for text in texts))
        self.assertTrue(any('Not supplied'==text for text in texts))
        self.verify_package(old_package,old_manifest)
        class_summary = next(table for table in old_manifest['tables'] if table['name'] == 'class_summary')
        events = SpoolReader(self.root,old_study,old_snapshot).entries['events']
        self.assertEqual(class_summary['source_table'], 'events')
        self.assertEqual(class_summary['source_population_rows'], 12)
        self.assertEqual(class_summary['source_sha256'], events['sha256'])
        self.assertEqual({row['study_class']:int(row['observed_passages'])
            for row in read_csv(old_package,old_manifest,'class_summary')},
            dict(LV=5,MV=2,HV=1,MC=1,UNKNOWN=3))
        old_bytes={path.name:path.read_bytes() for path in old_package.iterdir()}
        new_study,new_run,new_rows,new_snapshot=self.capture(corrected=True)
        new_evaluation=self.evaluate(new_study,new_snapshot)
        self.assertEqual(new_evaluation['summary']['class_counts'],dict(LV=4,MV=3,HV=1,MC=1,UNKNOWN=3))
        self.assertNotEqual(old_evaluation['review_selection_sha256'],new_evaluation['review_selection_sha256'])
        new_package=self.root/'new-package'
        new_manifest=build_package(new_study,new_evaluation,new_package,project_root=self.root,sheet_row_limit=2)
        self.verify_package(new_package,new_manifest)
        self.assertEqual({row['study_class']:int(row['observed_passages'])
            for row in read_csv(new_package,new_manifest,'class_summary')},
            dict(LV=4,MV=3,HV=1,MC=1,UNKNOWN=3))
        # Re-export reads the retained old population, not the mutable later study/review state.
        rebuilt=self.root/'old-rebuilt'
        rebuilt_manifest=build_package(deepcopy(old_study),deepcopy(old_evaluation),rebuilt,project_root=self.root,sheet_row_limit=2)
        self.verify_package(rebuilt,rebuilt_manifest)
        self.assertEqual(read_csv(rebuilt,rebuilt_manifest,'class_summary'),read_csv(old_package,old_manifest,'class_summary'))
        self.assertEqual(read_csv(rebuilt,rebuilt_manifest,'operator_reviews'),read_csv(old_package,old_manifest,'operator_reviews'))
        self.assertEqual({path.name:path.read_bytes() for path in old_package.iterdir()},old_bytes)
        retained=list(SpoolReader(self.root,old_study,old_snapshot).rows('operator_reviews'))
        self.assertEqual(retained,rows['operator_reviews'])

    def test_profile_narrative_and_full_mode_remain_explicit(self):
        study,run,rows=prototype_fixture()
        original=deepcopy(study)
        profile=validate_profile(study['prototype_profile']);profile['run_id']=uid(999)
        narrative=validate_narrative(study['narrative']);narrative['methodology']='Changed copy'
        self.assertEqual(study,original)
        for value in ('automated_walkthrough','unknown_origin'):
            bad=deepcopy(study);bad['narrative']['entry_origin']=value
            with self.subTest(origin=value),self.assertRaises(ValueError): validate_study(bad)
        bad=deepcopy(study);bad['narrative']['methodology']='invalid\u0001text'
        with self.assertRaises(ValueError): validate_study(bad)
        bad=deepcopy(study);bad['calibrations']=[{}]
        with self.assertRaises(ValueError): validate_study(bad)
        legacy=new_study('Legacy default','Legacy site')
        self.assertEqual(validate_study(legacy)['schema_version'],1)
        self.assertNotIn('prototype_profile',legacy)

    def test_valid_control_reason_and_formula_prefix_backslash_text_export_losslessly(self):
        from study_tools.prototype_reports import (PROTOTYPE_CELL_ENCODING_PREFIX,
            PROTOTYPE_CELL_ENCODING,prototype_cell_encode,prototype_cell_decode)
        self.assertEqual(PROTOTYPE_CELL_ENCODING_PREFIX,'PROTOTYPE_JSON:')
        examples=[('note\u0001x','PROTOTYPE_JSON:"note\\u0001x"'),
            ('literal \\u0001','literal \\u0001'),
            ('PROTOTYPE_JSON:"literal"','PROTOTYPE_JSON:"PROTOTYPE_JSON:\\"literal\\""'),
            ('=SUM(1,2)','PROTOTYPE_JSON:"=SUM(1,2)"')]
        for original,expected in examples:
            with self.subTest(original=original):
                self.assertEqual(prototype_cell_encode(original),expected)
                self.assertEqual(prototype_cell_decode(expected),original)
        # Exactly one decode preserves a literal reserved-prefix payload.
        self.assertEqual(prototype_cell_decode(examples[2][1]),examples[2][0])
        study,run,rows=prototype_fixture(reason='note\u0001x')
        study['narrative']['findings']='=SUM(1,2)'
        study['narrative']['recommendations']='PROTOTYPE_JSON:"literal" \\ path\nNo invented recommendation'
        for index,review in enumerate(rows['operator_reviews']):
            review['reason']=examples[index%len(examples)][0]
            request={key:review[key] for key in ('schema_version','operation_id','target_identity_sha256',
                'study_class','actor','entry_origin','reason')}
            request['expected_revision']=review['review_revision']-1
            review['canonical_request_sha256']=digest(dict(track_id=review['track_id'],**request))
        snapshot=write_snapshot(self.root,study,run,rows)
        retained_bytes=(self.root/snapshot['manifest_ref']).parent.joinpath('operator_reviews.jsonl').read_bytes()
        evaluation=self.evaluate(study,snapshot)
        package=self.root/'control-text-package'
        manifest=build_package(study,evaluation,package,project_root=self.root,sheet_row_limit=3)
        self.verify_package(package,manifest)
        self.assertEqual(manifest['cell_encoding'],PROTOTYPE_CELL_ENCODING)
        exported=read_csv(package,manifest,'operator_reviews')
        self.assertEqual([prototype_cell_decode(row['reason']) for row in exported],
            [row['reason'] for row in rows['operator_reviews']])
        narratives={row['section']:prototype_cell_decode(row['text']) for row in read_csv(package,manifest,'narrative')}
        self.assertEqual(narratives,{key:study['narrative'][key] for key in ('methodology','findings','recommendations')})
        workbook=load_workbook(package/'study.xlsx',read_only=True,data_only=False)
        try:
            reasons=[]
            table=next(row for row in manifest['tables'] if row['name']=='operator_reviews')
            for part in table['parts']:
                iterator=workbook[part['sheet']].iter_rows()
                headers=[cell.value for cell in next(iterator)]
                position=headers.index('reason')
                for record in iterator:
                    self.assertNotEqual(record[position].data_type,'f','Review reason became an Excel formula')
                    reasons.append(prototype_cell_decode(record[position].value))
            self.assertEqual(reasons,[row['reason'] for row in rows['operator_reviews']])
        finally:workbook.close()
        self.assertEqual((self.root/snapshot['manifest_ref']).parent.joinpath('operator_reviews.jsonl').read_bytes(),retained_bytes)
        self.assertEqual(list(SpoolReader(self.root,study,snapshot).rows('operator_reviews')),rows['operator_reviews'])

