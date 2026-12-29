"""Tests for choosing the training views of the trained head, fitting it and writing its file."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import tempfile
import unittest

from dataset_tools.capture_classes import load_capture_taxonomy

TRAINING_RUNTIME = all(importlib.util.find_spec(name) is not None for name in ('numpy', 'sklearn', 'torch', 'safetensors'))
if TRAINING_RUNTIME:
    import numpy

    from classifier_benchmark import extraction, zero_shot_head_training as training
    from study_classification import zero_shot_head, zero_shot_policy
    from study_classification.zero_shot_scorer import SIGLIP2

TAXONOMY = load_capture_taxonomy()
DIMENSIONS = 8
SKIP_REASON = 'needs NumPy, scikit-learn, Torch and safetensors from .toolchain/crop-classifiers/.venv'


def synthetic_views(views_per_class, *, seed=7):
    """Well separated classes: every class sits on its own axis and each view adds a little noise."""
    generator = numpy.random.default_rng(seed)
    embeddings, class_codes = [], []
    for position, (code, count) in enumerate(views_per_class.items()):
        centre = numpy.zeros(DIMENSIONS)
        centre[position] = 1.0
        for _ in range(count):
            embeddings.append(centre + generator.normal(scale=0.05, size=DIMENSIONS))
            class_codes.append(code)
    return numpy.asarray(embeddings, dtype=numpy.float32), class_codes


@unittest.skipUnless(TRAINING_RUNTIME, SKIP_REASON)
class TrainingClassTests(unittest.TestCase):
    def test_scenery_is_fitted_as_its_own_class_and_unresolved_tracks_are_left_out(self):
        labels = {'t1': {'status': 'reviewed', 'capture_class': 'CAR'}, 't2': {'status': 'adjudicated', 'capture_class': 'VAN'},
                  't3': {'status': 'not_applicable', 'capture_class': ''}, 't4': {'status': 'unresolved', 'capture_class': ''}}
        self.assertEqual(training.training_classes(labels),
                         {'t1': 'CAR', 't2': 'VAN', 't3': zero_shot_head.NOT_A_VEHICLE})


@unittest.skipUnless(TRAINING_RUNTIME, SKIP_REASON)
class ChosenCropTests(unittest.TestCase):
    def setUp(self):
        self.manifest = {'source': {'width': 1000, 'height': 500},
                         'tracks': [{'source_track_id': 7, 'track_id': 't000007'}, {'source_track_id': 8, 'track_id': 't000008'}]}
        header = {'source': {'time_base_numerator': 1, 'time_base_denominator': 1000, 'frames': 30}}
        frames = []
        for frame_index in range(30):
            objects = [extraction.TrackedObject(7, 'car', 0.9, (0.4, 0.4, 0.5, 0.6), frame_index != 3),
                       extraction.TrackedObject(8, 'car', 0.9, (0.1, 0.1, 0.2, 0.2), True),
                       extraction.TrackedObject(9, 'car', 0.9, (0.6, 0.6, 0.7, 0.7), True)]
            frames.append(extraction.TrackedFrame(frame_index, frame_index * 100, tuple(objects)))
        self.run_ = extraction.StageOneRun(header, tuple(frames))

    def test_only_the_wanted_tracks_are_cropped_and_each_gets_the_views_the_classifier_would_choose(self):
        crops = training.chosen_crops(self.run_, self.manifest, {'t000007'})
        chosen = [(frame_index, track_id) for frame_index, items in sorted(crops.items()) for track_id, _ in items]
        self.assertEqual({track_id for _, track_id in chosen}, {'t000007'})
        self.assertEqual(len(chosen), zero_shot_policy.MAX_VIEWS_PER_TRACK)
        self.assertNotIn(3, crops)

    def test_a_crop_is_the_tracked_box_in_pixels_with_the_margin_of_the_classifier(self):
        crops = training.chosen_crops(self.run_, self.manifest, {'t000008'})
        bounds = {item[1] for items in crops.values() for item in items}
        self.assertEqual(bounds, {zero_shot_policy.crop_bounds((100.0, 50.0, 200.0, 100.0), 1000, 500)})


@unittest.skipUnless(TRAINING_RUNTIME, SKIP_REASON)
class FitTests(unittest.TestCase):
    def test_a_fitted_head_gives_the_probabilities_of_the_regression_it_came_from(self):
        import torch
        from sklearn.linear_model import LogisticRegression

        embeddings, class_codes = synthetic_views({'CAR': 40, 'VAN': 25, 'BUS': 10})
        classes, weights, bias = training.fit_head(embeddings, class_codes, inverse_regularisation=10.0)
        self.assertEqual(classes, ['BUS', 'CAR', 'VAN'])
        self.assertEqual((weights.shape, bias.shape, weights.dtype, bias.dtype),
                         ((3, DIMENSIONS), (3,), numpy.float32, numpy.float32))
        reference = LogisticRegression(C=10.0, max_iter=training.MAX_ITERATIONS).fit(embeddings, class_codes)
        ours = zero_shot_head.log_probabilities(torch.from_numpy(embeddings), torch.from_numpy(weights), torch.from_numpy(bias))
        self.assertTrue(numpy.allclose(ours.numpy(), reference.predict_log_proba(embeddings), atol=1e-4))
        self.assertEqual([classes[position] for position in ours.argmax(dim=1).tolist()], class_codes)

    def test_rejects_fewer_than_three_classes_and_rows_that_do_not_match_their_classes(self):
        embeddings, class_codes = synthetic_views({'CAR': 10, 'VAN': 10})
        with self.assertRaisesRegex(ValueError, 'at least three classes'):
            training.fit_head(embeddings, class_codes, inverse_regularisation=1.0)
        with self.assertRaisesRegex(ValueError, 'one embedding and one class'):
            training.fit_head(embeddings, class_codes[:-1], inverse_regularisation=1.0)


@unittest.skipUnless(TRAINING_RUNTIME, SKIP_REASON)
class WriteHeadTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / 'fixture-head.json'
        embeddings, class_codes = synthetic_views({'CAR': 20, 'VAN': 20, zero_shot_head.NOT_A_VEHICLE: 8})
        self.classes, self.weights, self.bias = training.fit_head(embeddings, class_codes, inverse_regularisation=1.0)

    def write(self, path=None):
        return training.write_head(path or self.path, version='fixture-head', taxonomy=TAXONOMY, classes=self.classes,
                                   weights=self.weights, bias=self.bias, zero_shot_weight=0.5, training={'datasets': ['fixture']})

    def test_a_written_head_loads_and_its_weights_read_back_unchanged(self):
        head = self.write()
        self.assertEqual(head, zero_shot_head.load_head(self.path, TAXONOMY, SIGLIP2))
        self.assertEqual((head['version'], head['classes'], head['zero_shot_weight']), ('fixture-head', self.classes, 0.5))
        self.assertEqual(head['weights_path'], self.path.with_suffix('.safetensors'))
        weights, bias = zero_shot_head.read_weights(head)
        self.assertTrue(numpy.array_equal(weights.numpy(), self.weights))
        self.assertTrue(numpy.array_equal(bias.numpy(), self.bias))

    def test_an_existing_head_is_never_written_over(self):
        self.write()
        with self.assertRaisesRegex(ValueError, 'already exists'):
            self.write()

    def test_rejects_a_description_that_is_not_a_json_file(self):
        with self.assertRaisesRegex(ValueError, r'\.json'):
            self.write(self.path.with_suffix('.txt'))


if __name__ == '__main__':
    unittest.main()
