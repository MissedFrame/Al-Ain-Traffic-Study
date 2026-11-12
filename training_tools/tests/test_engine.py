"""Real CPU-only backprop, safe checkpoint and exported probability checks."""
from __future__ import annotations

import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import torch


CANDIDATES = ('mobilenet_v3_small', 'yolov8n_cls')


class TensorGroups:
    """Synthetic tensors only; no source footage, rights or quality assertion."""
    def __init__(self, *, validation=False):
        self.validation = validation
        generator = torch.Generator().manual_seed(73)
        self.images = [torch.rand((3, 64, 64), generator=generator) for _ in range(4)]
        self.epochs = []

    def __len__(self):
        return 8 if self.validation else 4

    def __getitem__(self, index):
        group = index % 4
        return self.images[group], group, f"{'validation' if self.validation else 'train'}-{group}"

    def set_epoch(self, epoch):
        self.epochs.append(epoch)


class CpuModelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from training_tools.models import configure_cpu
        configure_cpu(threads=2, seed=82)

    def test_both_scratch_candidates_use_cpu_fp32_without_network(self):
        from training_tools.models import create_model
        with patch('socket.socket.connect', side_effect=AssertionError('Network forbidden in model creation')) as connect:
            for candidate in CANDIDATES:
                with self.subTest(candidate=candidate):
                    model = create_model(candidate).eval()
                    self.assertTrue(all(parameter.device.type == 'cpu' for parameter in model.parameters()))
                    self.assertTrue(all(parameter.dtype == torch.float32 for parameter in model.parameters()))
                    with torch.inference_mode():
                        logits = model(torch.zeros(2, 3, 64, 64))
                    self.assertEqual(tuple(logits.shape), (2, 4))
                    self.assertTrue(torch.isfinite(logits).all())
            connect.assert_not_called()

    def test_real_backward_updates_weights_for_both_candidates(self):
        from training_tools.models import configure_cpu, create_model
        for candidate in CANDIDATES:
            with self.subTest(candidate=candidate):
                configure_cpu(threads=2, seed=14)
                model = create_model(candidate).train()
                parameter = next(model.parameters())
                before = parameter.detach().clone()
                optimizer = torch.optim.SGD(model.parameters(), lr=.01)
                logits = model(torch.rand(2, 3, 64, 64))
                loss = torch.nn.functional.cross_entropy(logits, torch.tensor([0, 3]))
                self.assertTrue(torch.isfinite(loss))
                optimizer.zero_grad(set_to_none=True)
                loss.backward()
                self.assertTrue(any(p.grad is not None and bool(torch.isfinite(p.grad).all()) for p in model.parameters()))
                optimizer.step()
                self.assertFalse(torch.equal(before, parameter.detach()))

    def test_fixed_seed_recreates_identical_parameters(self):
        from training_tools.models import configure_cpu, create_model
        configure_cpu(threads=2, seed=17)
        first = create_model('mobilenet_v3_small').state_dict()
        configure_cpu(threads=2, seed=17)
        second = create_model('mobilenet_v3_small').state_dict()
        self.assertEqual(set(first), set(second))
        self.assertTrue(all(torch.equal(first[key], second[key]) for key in first))

    def test_gpu_build_and_invalid_cpu_settings_are_rejected(self):
        from training_tools.models import configure_cpu, create_model
        with patch.object(torch.version, 'cuda', 'TEST-NOT-A-REAL-CUDA-RUNTIME'):
            with self.assertRaises((ValueError, RuntimeError)):
                configure_cpu(threads=2, seed=42)
        for threads in (0, True, 100):
            with self.subTest(threads=threads), self.assertRaises((ValueError, TypeError)):
                configure_cpu(threads=threads, seed=42)
        with self.assertRaises(ValueError):
            create_model('unapproved-model')

    def test_checkpoint_hash_and_shape_guards(self):
        from training_tools.models import create_model, load_checkpoint, save_checkpoint
        with tempfile.TemporaryDirectory(prefix='cpu-checkpoint-test-only-') as directory:
            path = Path(directory) / 'model.pt'
            model = create_model('mobilenet_v3_small').eval()
            save_checkpoint(model, path, candidate='mobilenet_v3_small', input_size=64)
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            loaded = load_checkpoint(path, expected_sha256=digest, candidate='mobilenet_v3_small').eval()
            with torch.inference_mode():
                image = torch.rand(1, 3, 64, 64)
                torch.testing.assert_close(model(image), loaded(image), rtol=0, atol=0)
            with self.assertRaises((ValueError, RuntimeError)):
                load_checkpoint(path, expected_sha256='0' * 64)
            with self.assertRaises((ValueError, RuntimeError)):
                load_checkpoint(path, expected_sha256=digest, candidate='yolov8n_cls')
            bad = Path(directory) / 'wrong-shape.pt'
            torch.save({'state_dict': {'wrong': torch.ones(1)}}, bad)
            with self.assertRaises((ValueError, RuntimeError, KeyError)):
                load_checkpoint(bad, expected_sha256=hashlib.sha256(bad.read_bytes()).hexdigest())


class CpuTrainingTests(unittest.TestCase):
    def test_bounded_real_training_writes_scratch_artifacts_and_group_metrics(self):
        from training_tools.engine import TrainingSettings, train_model
        with tempfile.TemporaryDirectory(prefix='cpu-fit-test-only-') as directory:
            output = Path(directory) / 'run'
            output.mkdir()
            train, validation = TensorGroups(), TensorGroups(validation=True)
            settings = TrainingSettings(candidate='mobilenet_v3_small', epochs=1,
                batch_size=4, threads=2, seed=11, learning_rate=.01,
                patience=1, input_size=64)
            result = train_model(train, validation, settings, output,
                {'scope': 'synthetic tensors only; not a project model or actual reviewed footage'})
            self.assertIsInstance(result, dict)
            self.assertTrue((output / 'model.pt').is_file())
            self.assertTrue(train.epochs)
            self.assertEqual(train.epochs[0], 0)
            self.assertTrue(all('test' not in group for group in
                [validation[i][2] for i in range(len(validation))]))

    def test_settings_reject_unbounded_or_non_cpu_precision_shortcuts(self):
        from training_tools.engine import TrainingSettings
        for changes in ({'epochs': 0}, {'batch_size': 0}, {'threads': 0},
                        {'input_size': 63}, {'learning_rate': float('nan')},
                        {'candidate': 'unapproved'}):
            with self.subTest(changes=changes), self.assertRaises((ValueError, TypeError)):
                TrainingSettings(**changes).validate()


class CpuExportTests(unittest.TestCase):
    def test_onnx_and_openvino_probabilities_match_both_torch_candidates(self):
        import onnx
        import onnxruntime as ort
        from training_tools.export import export_model
        from training_tools.models import configure_cpu, create_model
        configure_cpu(threads=2, seed=91)
        with tempfile.TemporaryDirectory(prefix='cpu-export-test-only-') as directory:
            for candidate in CANDIDATES:
                with self.subTest(candidate=candidate):
                    model = create_model(candidate).eval()
                    inputs = torch.rand(2, 3, 64, 64)
                    path = Path(directory) / f'{candidate}.onnx'
                    with patch('socket.socket.connect', side_effect=AssertionError('Network forbidden in export')) as connect:
                        report = export_model(model, list(inputs), path,
                            input_size=64, run_openvino=True, threads=2)
                        connect.assert_not_called()
                    self.assertIsInstance(report, dict)
                    self.assertTrue(path.is_file())
                    onnx.checker.check_model(str(path))
                    options = ort.SessionOptions()
                    options.intra_op_num_threads = 2
                    session = ort.InferenceSession(str(path), sess_options=options,
                                                  providers=['CPUExecutionProvider'])
                    self.assertEqual(session.get_inputs()[0].shape, [1, 3, 64, 64])
                    self.assertEqual(session.get_outputs()[0].shape, [1, 4])
                    probabilities = session.run(None, {session.get_inputs()[0].name: inputs[:1].numpy()})[0]
                    self.assertTrue(np.isfinite(probabilities).all())
                    np.testing.assert_allclose(probabilities.sum(axis=1), 1, rtol=0, atol=1e-5)
                    self.assertTrue((probabilities >= 0).all())
                    self.assertEqual(session.get_providers(), ['CPUExecutionProvider'])


if __name__ == '__main__':
    unittest.main()
