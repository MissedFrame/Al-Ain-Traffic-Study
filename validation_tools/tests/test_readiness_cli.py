"""Preliminary gate, provenance, exclusive output and no-side-effect checks."""
import builtins
from contextlib import redirect_stdout
import copy
import hashlib
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from study_classification.tests import test_contracts_bundle as bundle_fixtures
from validation_tools.cli import main,write_report
from validation_tools.readiness import PROJECT_ROOT,inspect_readiness
from validation_tools.tests.test_evaluation import synthetic_document


class ReadinessTests(unittest.TestCase):
    digest=staticmethod(bundle_fixtures.BundleTests.digest)
    write_manifest=bundle_fixtures.BundleTests.write_manifest
    create_bundle=bundle_fixtures.BundleTests.create_bundle

    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.dataset=self.root/'data/pilot';self.dataset.mkdir(parents=True)
        source=PROJECT_ROOT/'config/taxonomies/alain-lvmvhv-mc-v1-draft.json'
        shutil.copyfile(source,self.dataset/'taxonomy.json')
        metadata={'schema_version':1,'dataset_version':'fabricated-draft-dataset',
            'taxonomy_version':'alain-lvmvhv-mc-v1-draft',
            'taxonomy_sha256':hashlib.sha256(source.read_bytes()).hexdigest(),
            'state':'draft','intended_use':'commercial','created_at':'2020-01-01T00:00:00Z'}
        self.save(self.dataset/'dataset_manifest.json',metadata)
        for name in ('manifest.jsonl','permissions.jsonl','split_manifest.jsonl'):
            (self.dataset/name).write_text('')
        self.protocol=json.loads((PROJECT_ROOT/'config/training/evaluation-protocol.example.json').read_text())
        self.protocol.update(dataset_version=metadata['dataset_version'],taxonomy_version=metadata['taxonomy_version'])
        self.protocol_path=self.root/'protocol.json';self.save(self.protocol_path,self.protocol)
        self.request={'schema_version':1,'request_id':'fixture-readiness','dataset_root':'data/pilot',
            'protocol':'protocol.json','bundle_manifest':None,'evaluation_input':None}
        self.request_path=self.root/'request.json';self.save(self.request_path,self.request)

    def save(self,path,value):
        path.write_text(json.dumps(value,sort_keys=True,allow_nan=False)+'\n',encoding='utf-8')

    def inspect(self):
        return inspect_readiness(self.request_path,project_root=self.root)

    def configure_candidate(self):
        path,manifest=self.create_bundle('bundle',bundle_fixtures.BUNDLE)
        self.request['bundle_manifest']=path.relative_to(self.root).as_posix()
        dataset=json.loads((self.dataset/'dataset_manifest.json').read_text())
        dataset.update(taxonomy_version=manifest['taxonomy_version'],taxonomy_sha256=manifest['assets']['taxonomy']['sha256'])
        self.save(self.dataset/'dataset_manifest.json',dataset)
        self.protocol['taxonomy_version']=manifest['taxonomy_version']
        self.save(self.protocol_path,self.protocol)
        doc=synthetic_document()
        doc['dataset_version']=dataset['dataset_version'];doc['taxonomy_version']=manifest['taxonomy_version']
        for event in doc['assessments']:
            event.update(bundle_id=manifest['bundle_id'],classifier_model_version=manifest['classifier_model_version'],
                         taxonomy_version=manifest['taxonomy_version'],
                         preprocessing_sha256=manifest['assets']['preprocessing']['sha256'])
            event['provenance']={**{name+'_sha256':manifest['assets'][name]['sha256'] for name in (
                'detector','tracker','classifier','taxonomy','preprocessing','calibration')},
                'engine':'openvino','device':'CPU','precision':'float32'}
        self.evaluation_path=self.root/'evaluation.json';self.save(self.evaluation_path,doc)
        self.request['evaluation_input']='evaluation.json'
        self.save(self.request_path,self.request)
        return manifest,doc

    def test_current_draft_is_blocked_with_no_media_or_activation(self):
        report=self.inspect()
        self.assertEqual(report['state'],'blocked')
        self.assertEqual(report['checks']['training_protocol']['status'],'draft')
        self.assertEqual(report['checks']['dataset_artifacts']['counts']['assets'],0)
        self.assertEqual(set(report['gates']),{f'P6-0{i}' for i in range(1,10)})
        self.assertTrue(all(gate['state']=='blocked' for gate in report['gates'].values()))
        for flag in ('classifier_release_ready','full_study_release_ready','release_approved','activation_performed','camera_started','test_pixels_decoded'):
            self.assertIs(report[flag],False)

    def test_fabricated_approved_bundle_and_matching_events_never_approve_release(self):
        self.configure_candidate()
        self.protocol.update(status='approved',approved_by='FABRICATED TEST ASSERTION',approved_at='2020-01-01T00:00:00Z',
            acceptance={'per_class_recall':dict.fromkeys(('LV','MV','HV','MC'),.01),'min_coverage':.01})
        self.save(self.protocol_path,self.protocol)
        report=self.inspect()
        self.assertEqual(report['state'],'blocked')
        self.assertTrue(report['checks']['composite_bundle']['bundle_local_readiness_asserted'])
        self.assertEqual(report['checks']['evaluation_candidate_binding']['state'],'passed')
        self.assertEqual(report['checks']['evaluation_dataset_identity']['state'],'passed')
        self.assertIn('synthetic_evidence_cannot_validate_real_accuracy',report['gates']['P6-03']['reasons'])
        self.assertFalse(report['release_approved'])

    def test_one_mismatched_candidate_context_is_invalid(self):
        _,doc=self.configure_candidate()
        for event in doc['assessments']:event['provenance']['classifier_sha256']='f'*64
        self.save(self.evaluation_path,doc)
        report=self.inspect()
        self.assertEqual(report['state'],'invalid')
        self.assertEqual(report['checks']['evaluation_candidate_binding']['reason'],'candidate_context_mismatch')

    def test_evaluation_dataset_identity_mismatch_is_invalid(self):
        _,doc=self.configure_candidate();doc['dataset_version']='different-dataset'
        self.save(self.evaluation_path,doc)
        report=self.inspect()
        self.assertEqual(report['checks']['evaluation_dataset_identity']['state'],'invalid')
        self.assertEqual(report['state'],'invalid')

    def test_extra_approval_claim_and_unsafe_paths_cannot_be_inputs(self):
        cases=[{**self.request,'release_approved':True},
            {**self.request,'protocol':'../outside.json'},
            {**self.request,'dataset_root':'C:/private'},
            {**self.request,'bundle_manifest':'bundle/asset:stream'}]
        for value in cases:
            with self.subTest(value=value),self.assertRaises(ValueError):
                self.save(self.request_path,value);self.inspect()

    def test_supplied_invalid_protocol_and_missing_optional_bundle_distinct(self):
        self.protocol['acceptance']['min_coverage']=True;self.save(self.protocol_path,self.protocol)
        self.assertEqual(self.inspect()['checks']['training_protocol']['state'],'invalid')
        self.protocol['acceptance']['min_coverage']=None;self.save(self.protocol_path,self.protocol)
        self.request['bundle_manifest']='absent.json';self.save(self.request_path,self.request)
        report=self.inspect()
        self.assertEqual(report['state'],'blocked')
        self.assertEqual(report['checks']['composite_bundle']['reason'],'bundle_file_missing')

    def test_input_mutation_between_check_and_final_snapshot_is_invalid(self):
        from validation_tools import readiness
        original=readiness.validate_protocol
        def mutate(path,metadata):
            result=original(path,metadata)
            path.write_text(path.read_text()+'\n')
            return result
        with patch.object(readiness,'validate_protocol',side_effect=mutate):report=self.inspect()
        self.assertEqual(report['state'],'invalid')
        self.assertEqual(report['checks']['snapshot_consistency']['reason'],'inputs_changed_during_inspection')

    def test_validator_cannot_replace_first_metadata_observation(self):
        from validation_tools import readiness
        original=readiness.validate_dataset
        def mutate(root,**kwargs):
            path=root/'dataset_manifest.json'
            value=json.loads(path.read_text());value['dataset_version']='changed-during-inspection'
            self.save(path,value)
            return original(root,**kwargs)
        with patch.object(readiness,'validate_dataset',side_effect=mutate):report=self.inspect()
        self.assertEqual(report['state'],'invalid')
        self.assertEqual(report['checks']['dataset_artifacts']['state'],'invalid')
        self.assertEqual(report['checks']['snapshot_consistency']['state'],'invalid')

    def test_readiness_has_no_network_process_model_or_database_imports(self):
        original=builtins.__import__
        forbidden={'torch','torchvision','openvino','onnxruntime','cv2','sqlalchemy','psycopg','traffic_api'}
        def guarded(name,*args,**kwargs):
            if name.split('.')[0] in forbidden:raise AssertionError('Forbidden runtime import')
            return original(name,*args,**kwargs)
        with (patch('builtins.__import__',side_effect=guarded),patch('socket.socket',side_effect=AssertionError('network')),
              patch('subprocess.Popen',side_effect=AssertionError('process'))):
            self.assertEqual(self.inspect()['state'],'blocked')

    def test_cli_exit_codes_and_exclusive_output(self):
        output=io.StringIO()
        target=self.root/'output/vision/readiness.json'
        with redirect_stdout(output):
            code=main(['readiness','--request',str(self.request_path),'--project-root',str(self.root),'--output',str(target)])
        self.assertEqual(code,2)
        self.assertEqual(json.loads(output.getvalue())['state'],'blocked')
        before=target.read_bytes()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(['readiness','--request',str(self.request_path),'--project-root',str(self.root),'--output',str(target)]),1)
        self.assertEqual(target.read_bytes(),before)
        with self.assertRaises(ValueError):write_report({},self.root/'data/should-not-write.json',project_root=self.root)
        self.assertFalse((self.root/'data/should-not-write.json').exists())

    def test_evaluate_cli_success_is_not_a_release_and_malformed_is_exit_one(self):
        path=self.root/'input.json';self.save(path,synthetic_document())
        output=io.StringIO()
        with redirect_stdout(output):self.assertEqual(main(['evaluate','--input',str(path)]),0)
        self.assertFalse(json.loads(output.getvalue())['release_approved'])
        path.write_text('{"schema_version":1,"schema_version":1}')
        with redirect_stdout(io.StringIO()):self.assertEqual(main(['evaluate','--input',str(path)]),1)

    def test_missing_dataset_does_not_skip_protocol_structure_validation(self):
        self.request['dataset_root']='missing-dataset';self.save(self.request_path,self.request)
        self.assertEqual(self.inspect()['state'],'blocked')
        self.save(self.protocol_path,{'random_approval':True})
        self.assertEqual(self.inspect()['state'],'invalid')

    def test_usage_errors_are_one_never_blocked_readiness_two(self):
        for args in ([],['evaluate'],['readiness'],['not-a-command']):
            with self.subTest(args=args),redirect_stdout(io.StringIO()),self.assertRaises(SystemExit) as failure:
                main(args)
            self.assertEqual(failure.exception.code,1)
