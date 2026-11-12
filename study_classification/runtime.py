"""Hash-bound static classifier adapter with explicit OpenVINO CPU FP32 execution."""
from __future__ import annotations

import json
import os

from dataset_tools.lifecycle import strict_json_object
from dataset_tools.validation import file_sha256
from . import CLASS_ORDER
from .contracts import validate_probabilities


class CpuClassifier:
    def __init__(self,bundle):
        os.environ['CI']='true'  # Upstream-supported process-only telemetry opt-out.
        from importlib.metadata import version
        if version('openvino')!='2026.4.1':
            raise ValueError('Classifier requires the locked OpenVINO 2026.4.1 runtime')
        import numpy as np
        import openvino as ov
        import onnx
        from .crops import CropConfig
        from .preprocessing import validate_preprocessing
        self.bundle=bundle
        recipe=validate_preprocessing(strict_json_object(bundle.files['preprocessing']))
        self.crop_config=CropConfig(input_size=recipe['input_size'],margin=recipe['margin'],pad_value=recipe['pad_value'])
        path=bundle.files['classifier']
        if file_sha256(path)!=bundle.manifest['assets']['classifier']['sha256']:
            raise ValueError('Classifier changed after bundle validation')
        graph=onnx.load(str(path),load_external_data=False)
        validate_embedded_tensors(graph,onnx)
        properties={item.key:item.value for item in graph.metadata_props}
        if (json.loads(properties.get('class_order','null'))!=list(CLASS_ORDER)
                or properties.get('precision')!='float32' or properties.get('output_semantics')!='softmax_probabilities'):
            raise ValueError('Classifier graph class order/output contract differs')
        core=ov.Core()
        model=core.read_model(str(path))
        size=recipe['input_size']
        if len(model.inputs)!=1 or len(model.outputs)!=1:
            raise ValueError('Classifier requires one static input and one probability output')
        if (model.input(0).get_partial_shape().is_dynamic or list(model.input(0).get_shape())!=[1,3,size,size]
                or model.output(0).get_partial_shape().is_dynamic or list(model.output(0).get_shape())!=[1,4]
                or model.input(0).get_element_type()!=ov.Type.f32 or model.output(0).get_element_type()!=ov.Type.f32):
            raise ValueError('Classifier must expose static FP32 [1,3,S,S] -> [1,4]')
        self.compiled=core.compile_model(model,'CPU',{'INFERENCE_PRECISION_HINT':'f32',
            'INFERENCE_NUM_THREADS':bundle.manifest['runtime']['threads'],'NUM_STREAMS':1,'PERFORMANCE_HINT':'LATENCY'})
        if list(self.compiled.get_property('EXECUTION_DEVICES'))!=['CPU']:
            raise ValueError('Classifier did not compile exclusively for CPU')
        if file_sha256(path)!=bundle.manifest['assets']['classifier']['sha256']:
            raise ValueError('Classifier changed during compilation')
        self.runtime={'engine':'openvino','device':'CPU','precision':'float32',
            'execution_devices':['CPU'],'threads':bundle.manifest['runtime']['threads']}

    def predict(self,owned_crop_bgr):
        from .crops import preprocess_crop_bgr
        tensor=preprocess_crop_bgr(owned_crop_bgr,self.crop_config)
        values=self.compiled({self.compiled.input(0):tensor[None,...]})[self.compiled.output(0)]
        if values.dtype.name!='float32' or values.shape!=(1,4):
            raise ValueError('Classifier output shape/precision differs')
        return validate_probabilities([float(value) for value in values[0]])


def validate_embedded_tensors(graph,onnx):
    """Inspect every tensor, including Constant attributes and nested functions."""
    pending=[(graph,0)];visited=0
    while pending:
        message,depth=pending.pop();visited+=1
        if depth>64 or visited>1_000_000:
            raise ValueError('Classifier protobuf structure exceeds supported bounds')
        if isinstance(message,onnx.TensorProto):
            if message.data_location==onnx.TensorProto.EXTERNAL or message.external_data:
                raise ValueError('Classifier may not reference unbound external tensor files')
            dtype=onnx.TensorProto.DataType.Name(message.data_type)
            if dtype in {'DOUBLE','BFLOAT16','COMPLEX64','COMPLEX128'} or (dtype.startswith('FLOAT') and dtype!='FLOAT'):
                raise ValueError('Only FP32 floating-point classifier tensors are permitted')
        for field,value in message.ListFields():
            if field.message_type is None:continue
            repeated=field.is_repeated if hasattr(field,'is_repeated') else field.label==field.LABEL_REPEATED
            pending.extend((item,depth+1) for item in value) if repeated else pending.append((value,depth+1))
