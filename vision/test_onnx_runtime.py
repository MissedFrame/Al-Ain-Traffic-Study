"""Provider-selection tests without a GPU, model download or media input."""
from pathlib import Path
from types import SimpleNamespace
import unittest

from onnx_runtime import create_session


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
        cuda = isinstance(providers[0], tuple)
        return Session(['CUDAExecutionProvider', 'CPUExecutionProvider'] if cuda and not self.failed_session else ['CPUExecutionProvider'])


class ProviderTests(unittest.TestCase):
    def test_selected_cuda_session_reports_cuda_and_disables_silent_fallback(self):
        session, info = create_session(Path('test.onnx'), 4, 'cuda', ort_module=Runtime())
        self.assertEqual(info['execution_provider'], 'CUDAExecutionProvider')
        self.assertEqual(info['device'], 'cuda:0')
        self.assertIsNone(info['fallback_reason'])
        self.assertTrue(session.python_fallback_disabled)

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


if __name__ == '__main__':
    unittest.main()
