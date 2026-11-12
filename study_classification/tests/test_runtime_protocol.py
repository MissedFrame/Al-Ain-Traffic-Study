"""Benign local graph/IPC regressions; no camera, external files or network."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
import onnx
from onnx import helper,TensorProto,numpy_helper

from study_classification.contracts import make_assessment
from study_classification.protocol import ProtocolWriter
from study_classification.handoff import AssessmentHandoff
from study_classification.runtime import CpuClassifier,validate_embedded_tensors
from study_classification.tests.test_contracts_bundle import token,assessment,provenance


class RuntimeTests(unittest.TestCase):
    def test_actual_cpu_fp32_static_graph_matches_numpy_and_makes_no_connection(self):
        with tempfile.TemporaryDirectory(prefix='study-runtime-synthetic-') as directory:
            root=Path(directory)
            weights=np.array([[.1,.2,.3,.4],[.4,.3,.2,.1],[.1,.3,.2,.4]],np.float32)
            graph=helper.make_graph([
                helper.make_node('ReduceMean',['images'],['means'],axes=[2,3],keepdims=0),
                helper.make_node('MatMul',['means','weights'],['logits']),
                helper.make_node('Softmax',['logits'],['probabilities'],axis=1)],'synthetic-classifier',
                [helper.make_tensor_value_info('images',TensorProto.FLOAT,[1,3,64,64])],
                [helper.make_tensor_value_info('probabilities',TensorProto.FLOAT,[1,4])],
                [numpy_helper.from_array(weights,'weights')])
            model=helper.make_model(graph,opset_imports=[helper.make_opsetid('',17)]);model.ir_version=10
            helper.set_model_props(model,{'class_order':'["LV","MV","HV","MC"]','precision':'float32','output_semantics':'softmax_probabilities'})
            onnx.save(model,str(root/'model.onnx'))
            from training_tools.data import Preprocessing
            (root/'preprocessing.json').write_text(json.dumps(Preprocessing(input_size=64).manifest()))
            bundle=SimpleNamespace(files={'classifier':root/'model.onnx','preprocessing':root/'preprocessing.json'},
                manifest={'assets':{'classifier':{'sha256':hashlib.sha256((root/'model.onnx').read_bytes()).hexdigest()}},'runtime':{'threads':1}})
            with patch('socket.socket.connect',side_effect=AssertionError('No external connection allowed')) as connect:
                adapter=CpuClassifier(bundle)
                image=np.empty((64,64,3),np.uint8);image[:]=[30,90,180]
                actual=adapter.predict(image)
                connect.assert_not_called()
            expected=np.array([180,90,30],np.float32)/255 @ weights
            expected=np.exp(expected-expected.max());expected/=expected.sum()
            np.testing.assert_allclose(actual,expected,atol=1e-6,rtol=1e-6)
            self.assertEqual(adapter.runtime['execution_devices'],['CPU'])

    def test_recursive_tensor_guard_rejects_external_metadata_without_reading_files(self):
        tensor=TensorProto(name='synthetic',data_type=TensorProto.FLOAT,dims=[1])
        tensor.data_location=TensorProto.EXTERNAL
        tensor.external_data.add(key='location',value='DO_NOT_OPEN_synthetic.bin')
        graph=helper.make_model(helper.make_graph([helper.make_node('Constant',[],['output'],value=tensor)],
            'metadata-only',[],[helper.make_tensor_value_info('output',TensorProto.FLOAT,[1])]))
        with self.assertRaisesRegex(ValueError,'external'):
            validate_embedded_tensors(graph,onnx)

    def test_recursive_tensor_guard_rejects_half_precision_constant(self):
        tensor=numpy_helper.from_array(np.ones(1,np.float16),'synthetic-half')
        graph=helper.make_model(helper.make_graph([helper.make_node('Constant',[],['output'],value=tensor)],
            'metadata-only',[],[helper.make_tensor_value_info('output',TensorProto.FLOAT16,[1])]))
        with self.assertRaisesRegex(ValueError,'FP32'):
            validate_embedded_tensors(graph,onnx)


class ProtocolTests(unittest.TestCase):
    def test_interleaved_frames_assessments_are_serialized_and_bounded(self):
        result=[];writer=ProtocolWriter(lambda item:result.append(json.dumps(item)),max_pending=2)
        for _ in range(2):self.assertTrue(writer.submit_metadata(assessment()))
        self.assertTrue(writer.submit_metadata(assessment()))
        threads=[threading.Thread(target=lambda:[writer.write({'type':'frame','frame_id':i,'image_jpeg_base64':'a'*(1024*1024)}) for i in range(2)]) for _ in range(2)]
        for thread in threads:thread.start()
        for thread in threads:thread.join(2);self.assertFalse(thread.is_alive())
        writer.flush()
        decoded=[json.loads(item) for item in result]
        self.assertEqual(sum(item['type']=='frame' for item in decoded),4)
        self.assertEqual(sum(item['type']=='assessment' for item in decoded),3)
        self.assertEqual(writer.snapshot()['dropped'],0)

    def test_saturated_metadata_retries_latest_until_deadline_with_visible_expiry(self):
        clock=[0.];outputs=[];writer=ProtocolWriter(outputs.append,max_pending=1,clock=lambda:clock[0])
        self.assertTrue(writer.submit_metadata(assessment()))
        for revision in (2,3):
            event=make_assessment(token(),revision=revision,status='pending',reason='insufficient_views',provenance=provenance())
            self.assertTrue(writer.submit_metadata(event))
        self.assertEqual(writer.snapshot()['retry_pending'],1)
        writer.flush()
        self.assertEqual([event['assessment_revision'] for event in outputs],[1,3])
        writer.submit_metadata(assessment());writer.submit_metadata(assessment())
        clock[0]=6;writer.flush()
        self.assertEqual(writer.snapshot()['retry_deadline_dropped'],1)

    def test_direct_serializer_and_status_reject_pixel_fields(self):
        writer=ProtocolWriter(lambda item:None)
        with self.assertRaises(ValueError):writer.write({'type':'assessment','image':'synthetic'})
        for payload in ({'type':'status','image':'synthetic'},
                        {'type':'status','session_id':token().session_id,'study_classification':{'image':'synthetic'},'protocol':{}}):
            with self.assertRaises(ValueError):writer.submit_metadata(payload)

    def test_frame_limit_includes_newline_and_interleaves_assessment(self):
        received=[];writer=ProtocolWriter(received.append)
        frame={'type':'frame','image_jpeg_base64':''}
        overhead=len(json.dumps(frame,separators=(',',':')).encode())+1
        frame['image_jpeg_base64']='a'*(2*1024*1024-overhead)
        writer.submit_metadata(assessment());writer.write(frame)
        self.assertEqual(len(json.dumps(received[0],separators=(',',':')).encode())+1,2*1024*1024)
        self.assertEqual(received[1]['type'],'assessment')
        with self.assertRaises(ValueError):writer.write({**frame,'image_jpeg_base64':frame['image_jpeg_base64']+'a'})


class HandoffTests(unittest.TestCase):
    def test_dedup_revision_identity_and_bounded_nonblocking_consumer(self):
        entered,release=threading.Event(),threading.Event();received=[]
        def consume(event):entered.set();release.wait(2);received.append(event)
        bridge=AssessmentHandoff(consume,camera_id=token().camera_id,max_pending=1)
        bridge.reset(token().session_id,token().bundle_id,provenance=provenance())
        try:
            self.assertTrue(bridge.accept(assessment()))
            self.assertTrue(entered.wait(1))
            self.assertFalse(bridge.accept(assessment()))
            second=make_assessment(token(),revision=2,status='pending',reason='insufficient_views',provenance=provenance())
            self.assertTrue(bridge.accept(second))
            third=make_assessment(token(),revision=3,status='pending',reason='insufficient_views',provenance=provenance())
            self.assertFalse(bridge.accept(third))
            wrong=copy.deepcopy(second);wrong['provenance']['classifier_sha256']='f'*64
            self.assertFalse(bridge.accept(wrong))
            self.assertEqual(bridge.snapshot()['pending'],1)
            self.assertFalse(bridge.snapshot()['durable'])
            bridge.reset()
            self.assertFalse(bridge.accept(second))
        finally:release.set();bridge.reset()
