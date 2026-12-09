"""Provider-selection tests without a GPU, model download or media input."""
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from onnx_runtime import configure_onnx, create_session


class Session:
    def __init__(self, providers):
        self.providers = providers
        self.python_fallback_disabled = False

    def get_providers(self):
        return self.providers

    def disable_fallback(self):
        self.python_fallback_disabled = True


class Options:
    def add_session_config_entry(self, *_args):
        pass


class Runtime:
    SessionOptions = Options
    ExecutionMode = SimpleNamespace(ORT_SEQUENTIAL=0)

    def __init__(self, *, available=True, failed_session=False, fail_load=False):
        self.available = available
        self.failed_session = failed_session
        self.fail_load = fail_load
        self.preloads = 0

    def preload_dlls(self, **_kwargs):
        self.preloads += 1
        if self.fail_load:
            raise OSError('Test missing DLL')

    def get_available_providers(self):
        return ['CUDAExecutionProvider', 'CPUExecutionProvider'] if self.available else ['CPUExecutionProvider']

    def InferenceSession(self, _weights, *, sess_options, providers):
        self.last_provider_options = providers
        cuda = isinstance(providers[0], tuple)
        return Session(['CUDAExecutionProvider', 'CPUExecutionProvider'] if cuda and not self.failed_session else ['CPUExecutionProvider'])


class ProviderTests(unittest.TestCase):
    def test_selected_cuda_session_reports_cuda_and_disables_silent_fallback(self):
        runtime = Runtime()
        session, info = create_session(Path('test.onnx'), 4, 'cuda', ort_module=runtime)
        self.assertEqual(info['execution_provider'], 'CUDAExecutionProvider')
        self.assertEqual(info['device'], 'cuda:0')
        self.assertIsNone(info['fallback_reason'])
        self.assertTrue(session.python_fallback_disabled)
        self.assertEqual(info['use_tf32'], 0)
        self.assertEqual(runtime.last_provider_options[0][1]['use_tf32'], 0)

    def test_opt_in_tf32_is_passed_to_cuda_and_reported(self):
        runtime = Runtime()
        _session, info = create_session(Path('test.onnx'), 4, 'cuda', ort_module=runtime, use_tf32=1)
        self.assertEqual(info['use_tf32'], 1)
        self.assertEqual(runtime.last_provider_options[0][1]['use_tf32'], 1)
        for device, option in (('cpu', 1), ('cuda', 2), ('cuda', True)):
            with self.assertRaisesRegex(ValueError, 'TF32 requires CUDA'):
                create_session(Path('test.onnx'), 4, device, ort_module=runtime, use_tf32=option)

    def test_available_provider_is_insufficient_when_session_falls_back(self):
        with self.assertRaisesRegex(RuntimeError, 'fallback is disabled'):
            create_session(Path('test.onnx'), 4, 'cuda', ort_module=Runtime(failed_session=True))

    def test_missing_cuda_provider_is_a_strict_error(self):
        with self.assertRaisesRegex(RuntimeError, 'fallback is disabled'):
            create_session(Path('test.onnx'), 4, 'cuda', ort_module=Runtime(available=False))

    def test_explicit_fallback_reports_cpu_and_keeps_requested_cuda(self):
        _session, info = create_session(Path('test.onnx'), 4, 'cuda', allow_cpu_fallback=True,
                                        ort_module=Runtime(fail_load=True))
        self.assertEqual(info['requested_device'], 'cuda')
        self.assertEqual(info['device'], 'cpu')
        self.assertEqual(info['execution_provider'], 'CPUExecutionProvider')
        self.assertTrue(info['fallback_reason'])

    def test_cpu_mode_does_not_load_nvidia_libraries(self):
        runtime = Runtime(fail_load=True)
        _session, info = create_session(Path('test.onnx'), 4, 'cpu', ort_module=runtime)
        self.assertEqual(runtime.preloads, 0)
        self.assertEqual(info['device'], 'cpu')
        self.assertIsNone(info['fallback_reason'])


class PredictorInputTests(unittest.TestCase):
    def setUp(self):
        self.output_shape = (1, 84, 33600)
        self.tensor = SimpleNamespace(shape=self.output_shape, data_ptr=lambda: 123)
        self.backend = Mock(onnx=True, dynamic=False, fp16=False, bindings=[self.tensor])
        self.torch = SimpleNamespace(float32=object(), zeros=Mock(return_value=object()), set_num_threads=Mock())
        self.detector = SimpleNamespace(_model=SimpleNamespace(predictor=None))
        self.overrides = {}
        test = self

        class Predictor:
            def __init__(self, *, overrides):
                test.overrides.update(overrides)
                self.args = SimpleNamespace(**overrides)

            def setup_model(self, model, verbose=True):
                self.model = test.backend
                self.args.imgsz = [640, 640]  # The upstream setup can replace overrides with export metadata.

        self.enterContext(patch.dict(sys.modules, {'torch': self.torch,
            'ultralytics.models.yolo.detect': SimpleNamespace(DetectionPredictor=Predictor)}))
        self.enterContext(patch.dict('os.environ'))

    def session(self, shape, *, input_type='tensor(float)'):
        binding = SimpleNamespace(bind_output=Mock())
        return SimpleNamespace(get_inputs=lambda: [SimpleNamespace(shape=shape, type=input_type)],
            get_outputs=lambda: [SimpleNamespace(shape=self.output_shape, type='tensor(float)', name='output0')],
            io_binding=lambda: binding)

    def test_1280_sets_predictor_size_and_warms_up_exact_static_input_on_cuda(self):
        shape = (1, 3, 1280, 1280)
        session = self.session(shape)
        info = {'device': 'cuda:0', 'execution_provider': 'CUDAExecutionProvider'}
        with patch('onnx_runtime.create_session', return_value=(session, info)) as create:
            actual = configure_onnx(self.detector, Path('local-1280.onnx'), 4, 'cuda', input_size=1280)
        self.assertEqual(actual, info)
        create.assert_called_once_with(Path('local-1280.onnx'), 4, 'cuda', allow_cpu_fallback=False, use_tf32=0)
        self.assertEqual(self.overrides['imgsz'], 1280)
        self.assertEqual(self.detector._model.predictor.args.imgsz, 1280)
        self.torch.zeros.assert_called_once_with(shape, dtype=self.torch.float32)
        self.backend.assert_called_once_with(self.torch.zeros.return_value)
        self.assertIs(self.backend.session, session)
        self.assertEqual(session.io_binding().bind_output.call_args.kwargs['shape'], self.output_shape)

    def test_default_retains_640_input_without_cuda_warmup(self):
        session = self.session((1, 3, 640, 640))
        with patch('onnx_runtime.create_session', return_value=(session, {'device': 'cpu'})):
            configure_onnx(self.detector, Path('local-640.onnx'), 4, 'cpu')
        self.assertEqual(self.overrides['imgsz'], 640)
        self.assertEqual(self.detector._model.predictor.args.imgsz, 640)
        self.torch.zeros.assert_not_called()

    def test_static_size_and_dtype_mismatch_fail_before_warmup_or_binding(self):
        cases = [((1, 3, 640, 640), 'tensor(float)'), ((1, 3, 'height', 'width'), 'tensor(float)'),
                 ((1, 3, 1280, 1280), 'tensor(float16)')]
        for shape, dtype in cases:
            with self.subTest(shape=shape, dtype=dtype):
                session = self.session(shape, input_type=dtype)
                with patch('onnx_runtime.create_session', return_value=(session, {'device': 'cuda:0'})):
                    with self.assertRaisesRegex(RuntimeError, 'input shape/type'):
                        configure_onnx(self.detector, Path('local.onnx'), 4, 'cuda', input_size=1280)
                session.io_binding().bind_output.assert_not_called()
                self.torch.zeros.assert_not_called()
                self.assertIsNone(self.detector._model.predictor)

    def test_explicit_warmup_fallback_revalidates_cpu_input_shape(self):
        self.backend.side_effect = OSError('CUDA warmup failed')
        gpu = self.session((1, 3, 1280, 1280))
        cpu = self.session((1, 3, 640, 640))
        with patch('onnx_runtime.create_session', side_effect=[(gpu, {'device': 'cuda:0'}), (cpu, {'device': 'cpu'})]):
            with self.assertRaisesRegex(RuntimeError, 'input shape/type'):
                configure_onnx(self.detector, Path('local.onnx'), 4, 'cuda', input_size=1280, allow_cpu_fallback=True)
        cpu.io_binding().bind_output.assert_not_called()
        self.assertIsNone(self.detector._model.predictor)


if __name__ == '__main__':
    unittest.main()
