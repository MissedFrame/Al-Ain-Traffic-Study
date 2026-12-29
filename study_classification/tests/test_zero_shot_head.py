"""Tests for the description file of the trained head and for reading its weights."""
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

from dataset_tools.capture_classes import load_capture_taxonomy
from study_classification import zero_shot_head
from study_classification.zero_shot_scorer import SIGLIP2

TAXONOMY = load_capture_taxonomy()
TENSOR_RUNTIME = all(importlib.util.find_spec(name) is not None for name in ('numpy', 'torch', 'safetensors'))
WEIGHT_BYTES = b'weights of the fixture head'


class HeadDescriptionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / 'head.json'
        (Path(self.temporary.name) / 'head.safetensors').write_bytes(WEIGHT_BYTES)
        self.document = {
            'schema_version': 1, 'version': 'fixture-head', 'taxonomy_version': TAXONOMY['version'],
            'checkpoint': zero_shot_head.checkpoint_binding(SIGLIP2), 'embedding': zero_shot_head.embedding_kind(SIGLIP2),
            'method': zero_shot_head.METHOD, 'classes': ['BUS', 'CAR', zero_shot_head.NOT_A_VEHICLE, 'VAN'],
            'weights_file': 'head.safetensors', 'weights_sha256': hashlib.sha256(WEIGHT_BYTES).hexdigest(),
            'zero_shot_weight': 1.0, 'training': {'datasets': ['fixture']}}

    def loaded(self):
        self.path.write_text(json.dumps(self.document), encoding='utf-8')
        return zero_shot_head.load_head(self.path, TAXONOMY, SIGLIP2)

    def rejected(self, pattern):
        with self.assertRaisesRegex(ValueError, pattern):
            self.loaded()

    def test_a_head_loads_with_its_classes_its_weight_and_both_digests(self):
        head = self.loaded()
        self.assertEqual(head['classes'], ['BUS', 'CAR', zero_shot_head.NOT_A_VEHICLE, 'VAN'])
        self.assertEqual(head['zero_shot_weight'], 1.0)
        self.assertEqual(head['weights_path'], self.path.with_name('head.safetensors'))
        self.assertEqual(head['weights_sha256'], hashlib.sha256(WEIGHT_BYTES).hexdigest())
        self.assertEqual(head['sha256'], hashlib.sha256(self.path.read_bytes()).hexdigest())

    def test_rejects_weights_that_differ_from_the_pinned_digest(self):
        self.path.with_name('head.safetensors').write_bytes(b'other weights')
        self.rejected('differs from the pinned SHA-256')

    def test_rejects_a_weights_file_outside_the_directory_of_the_description(self):
        self.document['weights_file'] = '../head.safetensors'
        self.rejected('beside the head description')

    def test_rejects_weights_that_are_not_safetensors(self):
        self.document['weights_file'] = 'head.pkl'
        self.rejected('safetensors')

    def test_the_binding_names_the_repository_the_revision_and_the_weights_of_the_model(self):
        self.assertEqual(zero_shot_head.checkpoint_binding(SIGLIP2), {
            'repository': SIGLIP2.repository, 'revision': SIGLIP2.revision,
            'weights_sha256': SIGLIP2.provenance()['weights_sha256']})

    def test_rejects_a_head_fitted_on_another_model(self):
        self.document['checkpoint'] = {**self.document['checkpoint'], 'revision': '0' * 40}
        self.rejected('different model')
        self.document['checkpoint'] = zero_shot_head.checkpoint_binding(SIGLIP2)
        self.document['embedding'] = 'l2_normalised_class_token'
        self.rejected('another embedding')

    def test_rejects_a_head_fitted_for_another_taxonomy(self):
        self.document['taxonomy_version'] = 'some-other-taxonomy'
        self.rejected('different taxonomy')

    def test_rejects_a_class_the_taxonomy_does_not_hold_and_a_repeated_class(self):
        self.document['classes'] = ['BUS', 'CAR', 'TRAM']
        self.rejected('each a capture class')
        self.document['classes'] = ['BUS', 'CAR', 'CAR']
        self.rejected('distinct classes')

    def test_rejects_a_negative_weight_and_a_weight_that_is_not_a_number(self):
        self.document['zero_shot_weight'] = -0.5
        self.rejected('zero_shot_weight')
        self.document['zero_shot_weight'] = True
        self.rejected('zero_shot_weight')

    def test_rejects_a_missing_and_an_unknown_field(self):
        del self.document['training']
        self.rejected('documented fields')
        self.document['training'] = {'datasets': ['fixture']}
        self.document['threshold'] = 0.5
        self.rejected('documented fields')

    def test_rejects_a_head_that_does_not_say_what_it_was_fitted_on(self):
        self.document['training'] = {}
        self.rejected('fitted on')


@unittest.skipUnless(TENSOR_RUNTIME, 'needs NumPy, Torch and safetensors from .toolchain/crop-classifiers/.venv')
class HeadWeightTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.weights_path = Path(self.temporary.name) / 'head.safetensors'
        self.head = {'classes': ['BUS', 'CAR', 'VAN'], 'weights_path': self.weights_path}

    def save(self, **tensors):
        from safetensors.numpy import save_file

        save_file(tensors, str(self.weights_path))

    def test_the_weights_come_back_with_one_row_and_one_bias_per_class(self):
        import numpy

        matrix = numpy.arange(12, dtype=numpy.float32).reshape(3, 4)
        self.save(weights=matrix, bias=numpy.asarray([0.5, -0.5, 0.0], dtype=numpy.float32))
        weights, bias = zero_shot_head.read_weights(self.head)
        self.assertEqual(weights.tolist(), matrix.tolist())
        self.assertEqual(bias.tolist(), [0.5, -0.5, 0.0])

    def test_rejects_weights_for_another_number_of_classes_and_a_stray_tensor(self):
        import numpy

        self.save(weights=numpy.zeros((2, 4), dtype=numpy.float32), bias=numpy.zeros(2, dtype=numpy.float32))
        with self.assertRaisesRegex(ValueError, 'per class'):
            zero_shot_head.read_weights(self.head)
        self.save(weights=numpy.zeros((3, 4), dtype=numpy.float32), bias=numpy.zeros(3, dtype=numpy.float32),
                  extra=numpy.zeros(1, dtype=numpy.float32))
        with self.assertRaisesRegex(ValueError, 'exactly a weight matrix and a bias'):
            zero_shot_head.read_weights(self.head)

    def test_rejects_weights_that_are_not_finite_or_not_float32(self):
        import numpy

        matrix = numpy.zeros((3, 4), dtype=numpy.float32)
        matrix[1, 2] = numpy.inf
        self.save(weights=matrix, bias=numpy.zeros(3, dtype=numpy.float32))
        with self.assertRaisesRegex(ValueError, 'not finite'):
            zero_shot_head.read_weights(self.head)
        self.save(weights=numpy.zeros((3, 4), dtype=numpy.float64), bias=numpy.zeros(3, dtype=numpy.float64))
        with self.assertRaisesRegex(ValueError, 'float32'):
            zero_shot_head.read_weights(self.head)

    def test_log_probabilities_are_the_softmax_of_the_linear_scores(self):
        import torch

        weights = torch.tensor([[1.0, 0.0], [0.0, 1.0], [0.0, 0.0]])
        bias = torch.tensor([0.0, 0.0, 1.0])
        rows = zero_shot_head.log_probabilities(torch.tensor([[2.0, 0.0]]), weights, bias)
        expected = torch.log_softmax(torch.tensor([[2.0, 0.0, 1.0]]), dim=-1)
        self.assertTrue(torch.allclose(rows, expected))
        self.assertAlmostEqual(float(rows.exp().sum()), 1.0, places=6)


if __name__ == '__main__':
    unittest.main()
