"""Stored scores, written predictions and crop reading of the benchmark crop classifiers, without any model."""
from __future__ import annotations

import hashlib
from pathlib import Path
import tempfile
import unittest

from PIL import Image

from classifier_benchmark import contract, crop_classifiers
from classifier_benchmark.tests.test_contract import example_manifest
from dataset_tools.capture_classes import load_capture_taxonomy

TAXONOMY = load_capture_taxonomy()
CAPTURE_CODES = [item['code'] for item in TAXONOMY['classes']]


def write_crops(directory, manifest, sizes):
    for (_, _, relative), size in zip(crop_classifiers.manifest_views(manifest), sizes, strict=True):
        path = Path(directory) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new('RGB', size, (200, 30, 30)).save(path, quality=95)


class WidthEncoder:
    """Stands in for a model: one row per crop holding the width and height it was given."""

    def __init__(self):
        self.batch_sizes = []

    def encode(self, images):
        self.batch_sizes.append(len(images))
        return [[float(image.width), float(image.height)] for image in images]


class ScoreTests(unittest.TestCase):
    def test_the_best_class_wins_and_a_tie_goes_to_the_first_listed_class(self):
        self.assertEqual(crop_classifiers.view_prediction('v0', {'CAR': 0.2, 'BUS': 0.7}),
                         {'view_id': 'v0', 'label': 'BUS', 'score': 0.7, 'scores': {'CAR': 0.2, 'BUS': 0.7}})
        self.assertEqual(crop_classifiers.view_prediction('v0', {'CAR': 0.4, 'BUS': 0.4})['label'], 'CAR')

    def test_stored_scores_keep_six_significant_digits_so_that_a_large_run_stays_readable(self):
        entry = crop_classifiers.view_prediction('v0', {'CAR': 0.123456789, 'BUS': 0.000000123456789, 'VAN': 1.0000000002})
        self.assertEqual(entry['scores'], {'CAR': 0.123457, 'BUS': 1.23457e-07, 'VAN': 1.0})
        self.assertEqual((entry['label'], entry['score']), ('VAN', 1.0))

    def test_the_label_is_chosen_before_rounding(self):
        entry = crop_classifiers.view_prediction('v0', {'CAR': 0.50000001, 'BUS': 0.50000002})
        self.assertEqual((entry['label'], entry['scores']), ('BUS', {'CAR': 0.5, 'BUS': 0.5}))


class PredictionTests(unittest.TestCase):
    def test_writes_one_scored_entry_per_view_in_capture_classes(self):
        manifest = example_manifest()
        views = [(track_id, view_id) for track_id, view_id, _ in crop_classifiers.manifest_views(manifest)]
        prompt_classes = [code for code in CAPTURE_CODES for _ in range(2)]
        logits = [[4.0 if code == wanted else -6.0 for code in prompt_classes] for wanted in ('PICKUP', 'PICKUP', 'BUS')]
        predictions = crop_classifiers.zero_shot_predictions(
            manifest, run_id='siglip2-zero-shot', label_space=CAPTURE_CODES, views=views, prompt_logits=logits,
            prompt_classes=prompt_classes, model={'name': 'fixture'})
        with tempfile.TemporaryDirectory() as directory:
            written = contract.write_predictions(Path(directory), predictions, manifest)
            self.assertEqual(written.name, 'siglip2-zero-shot.json')
            stored = contract.load_predictions(written, manifest)
        self.assertEqual(stored['label_space'], CAPTURE_CODES)
        self.assertEqual({track_id: [entry['label'] for entry in entries] for track_id, entries in stored['tracks'].items()},
                         {'t000001': ['PICKUP', 'PICKUP'], 't000002': ['BUS']})
        for entries in stored['tracks'].values():
            for entry in entries:
                self.assertEqual(list(entry['scores']), CAPTURE_CODES)
                self.assertEqual(entry['score'], entry['scores'][entry['label']])


class CropTests(unittest.TestCase):
    def test_encodes_every_crop_once_in_manifest_order_and_in_batches(self):
        manifest = example_manifest()
        encoder = WidthEncoder()
        with tempfile.TemporaryDirectory() as directory:
            write_crops(directory, manifest, [(40, 20), (60, 30), (16, 48)])
            encoded = crop_classifiers.encode_crops(Path(directory), manifest, encoder, batch_size=2)
            expected_hash = hashlib.sha256((Path(directory) / 'crops/t000002/v0.jpg').read_bytes()).hexdigest()
        self.assertEqual(encoded['views'], [('t000001', 'v0'), ('t000001', 'v1'), ('t000002', 'v0')])
        self.assertEqual(encoded['rows'], [[40.0, 20.0], [60.0, 30.0], [16.0, 48.0]])
        self.assertEqual(encoder.batch_sizes, [2, 1])
        self.assertEqual(encoded['crop_sha256'][2], expected_hash)
        self.assertEqual(encoded['measurement']['crops'], 3)

    def test_a_missing_crop_stops_the_run(self):
        manifest = example_manifest()
        with tempfile.TemporaryDirectory() as directory:
            write_crops(directory, manifest, [(40, 20), (60, 30), (16, 48)])
            (Path(directory) / 'crops/t000001/v1.jpg').unlink()
            with self.assertRaises(FileNotFoundError):
                crop_classifiers.encode_crops(Path(directory), manifest, WidthEncoder(), batch_size=8)


class CheckpointTests(unittest.TestCase):
    def test_every_real_checkpoint_pins_safetensors_weights_and_a_commercial_licence(self):
        for checkpoint in crop_classifiers.CHECKPOINTS.values():
            self.assertEqual(checkpoint.license, 'Apache-2.0')
            self.assertRegex(checkpoint.revision, r'^[0-9a-f]{40}$')
            self.assertIn(crop_classifiers.WEIGHTS, checkpoint.files)
            self.assertTrue(all(len(digest) == 64 for digest in checkpoint.files.values()))
            self.assertFalse(any(name.endswith(('.bin', '.pt', '.pth', '.pkl')) for name in checkpoint.files))


if __name__ == '__main__':
    unittest.main()
