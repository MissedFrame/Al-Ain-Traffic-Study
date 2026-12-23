"""Prompt files, score handling and written predictions of the crop classifiers, without any model."""
from __future__ import annotations

import copy
import hashlib
import json
import math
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


class PromptFileTests(unittest.TestCase):
    def setUp(self):
        self.document = json.loads(crop_classifiers.DEFAULT_PROMPTS.read_text(encoding='utf-8'))

    def loaded(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'prompts.json'
            path.write_text(json.dumps(self.document), encoding='utf-8')
            return crop_classifiers.load_prompts(path, TAXONOMY)

    def rejected(self, pattern):
        with self.assertRaisesRegex(ValueError, pattern):
            self.loaded()

    def test_the_shipped_prompts_describe_every_capture_class_several_times(self):
        prompts = crop_classifiers.load_prompts(crop_classifiers.DEFAULT_PROMPTS, TAXONOMY)
        self.assertEqual(list(prompts['classes']), CAPTURE_CODES)
        self.assertEqual(prompts['sha256'], hashlib.sha256(crop_classifiers.DEFAULT_PROMPTS.read_bytes()).hexdigest())
        for code, texts in prompts['classes'].items():
            self.assertGreaterEqual(len(texts), 4, code)
            self.assertTrue(all('{}' not in text for text in texts), code)

    def test_every_template_is_combined_with_every_description(self):
        self.document['templates'] = ['a photo of {}.', 'a view from above of {}.']
        self.document['classes']['BUS'] = ['a long bus', 'a coach']
        self.assertEqual(self.loaded()['classes']['BUS'],
                         ['a photo of a long bus.', 'a view from above of a long bus.',
                          'a photo of a coach.', 'a view from above of a coach.'])

    def test_rejects_a_missing_or_an_unknown_class(self):
        missing = copy.deepcopy(self.document)
        del self.document['classes']['PICKUP']
        self.rejected('every capture class')
        self.document = missing
        self.document['classes']['TRAM'] = ['a tram on rails', 'a street car']
        self.rejected('every capture class')

    def test_rejects_a_class_with_a_single_description(self):
        self.document['classes']['VAN'] = ['a van']
        self.rejected('VAN descriptions must list at least 2')

    def test_rejects_one_description_shared_by_two_classes(self):
        self.document['classes']['MINIBUS'][0] = self.document['classes']['BUS'][0]
        self.rejected('share a description')

    def test_rejects_a_template_without_exactly_one_placeholder(self):
        for template in ('a photo of a vehicle.', 'a photo of {} and {}.'):
            self.document['templates'] = [template]
            self.rejected('placeholder')

    def test_rejects_text_the_model_would_not_read_as_written(self):
        self.document['classes']['CAR'][0] = 'a Sedan or an SUV'
        self.rejected('lower case')

    def test_rejects_prompts_written_for_another_taxonomy(self):
        self.document['taxonomy_version'] = 'alain-lvmvhv-mc-v1-draft'
        self.rejected('different taxonomy')


class ScoreTests(unittest.TestCase):
    def test_a_class_score_is_the_sigmoid_of_its_mean_prompt_logit(self):
        scores = crop_classifiers.class_scores([2.0, 4.0, -3.0, -5.0], ['BUS', 'BUS', 'CAR', 'CAR'], ['CAR', 'BUS'])
        self.assertEqual(list(scores), ['CAR', 'BUS'])
        self.assertAlmostEqual(scores['BUS'], 1 / (1 + math.exp(-3.0)))
        self.assertAlmostEqual(scores['CAR'], 1 / (1 + math.exp(4.0)))

    def test_scores_are_independent_and_do_not_share_a_total_of_one(self):
        nothing_matches = crop_classifiers.class_scores([-9.0, -8.0], ['CAR', 'BUS'], ['CAR', 'BUS'])
        both_match = crop_classifiers.class_scores([6.0, 5.0], ['CAR', 'BUS'], ['CAR', 'BUS'])
        self.assertLess(sum(nothing_matches.values()), 0.001)
        self.assertGreater(sum(both_match.values()), 1.9)

    def test_extreme_logits_stay_within_zero_and_one(self):
        scores = crop_classifiers.class_scores([-2000.0, 2000.0], ['CAR', 'BUS'], ['CAR', 'BUS'])
        self.assertEqual(scores, {'CAR': 0.0, 'BUS': 1.0})

    def test_rejects_a_class_without_a_prompt_and_a_logit_that_is_not_finite(self):
        with self.assertRaisesRegex(ValueError, 'Every class needs'):
            crop_classifiers.class_scores([1.0], ['CAR'], ['CAR', 'BUS'])
        with self.assertRaisesRegex(ValueError, 'not finite'):
            crop_classifiers.class_scores([float('nan'), 1.0], ['CAR', 'BUS'], ['CAR', 'BUS'])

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

    def test_letterbox_keeps_the_whole_crop_at_its_proportions(self):
        fill = (10, 200, 10)
        square = crop_classifiers.letterbox(Image.new('RGB', (200, 50), (250, 250, 250)), 64, fill)
        self.assertEqual(square.size, (64, 64))
        self.assertEqual(square.getpixel((32, 2)), fill)
        self.assertEqual(square.getpixel((32, 61)), fill)
        self.assertEqual(square.getpixel((2, 32)), (250, 250, 250))
        self.assertEqual(square.getpixel((61, 32)), (250, 250, 250))


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.checkpoint = crop_classifiers.Checkpoint(
            name='fixture-model', repository='example/fixture', revision='0' * 40, license='Apache-2.0', input_side=32,
            embedding='fixture', files={crop_classifiers.WEIGHTS: hashlib.sha256(b'weights').hexdigest(),
                                        'config.json': hashlib.sha256(b'{}').hexdigest()})
        directory = self.checkpoint.directory(self.root)
        directory.mkdir(parents=True)
        (directory / crop_classifiers.WEIGHTS).write_bytes(b'weights')
        (directory / 'config.json').write_bytes(b'{}')

    def test_accepts_exactly_the_pinned_files(self):
        self.assertEqual(crop_classifiers.verify_checkpoint(self.checkpoint, self.root), self.checkpoint.directory(self.root))

    def test_rejects_changed_weights(self):
        (self.checkpoint.directory(self.root) / crop_classifiers.WEIGHTS).write_bytes(b'other weights')
        with self.assertRaisesRegex(ValueError, 'differs from the pinned SHA-256'):
            crop_classifiers.verify_checkpoint(self.checkpoint, self.root)

    def test_rejects_a_file_outside_the_pinned_snapshot(self):
        (self.checkpoint.directory(self.root) / 'pytorch_model.bin').write_bytes(b'pickle')
        with self.assertRaisesRegex(ValueError, 'outside the pinned snapshot: pytorch_model.bin'):
            crop_classifiers.verify_checkpoint(self.checkpoint, self.root)

    def test_reports_a_checkpoint_that_was_never_installed(self):
        with self.assertRaisesRegex(ValueError, 'setup-crop-classifiers.py'):
            crop_classifiers.verify_checkpoint(crop_classifiers.DINOV2, self.root)

    def test_every_real_checkpoint_pins_safetensors_weights_and_a_commercial_licence(self):
        for checkpoint in crop_classifiers.CHECKPOINTS.values():
            self.assertEqual(checkpoint.license, 'Apache-2.0')
            self.assertRegex(checkpoint.revision, r'^[0-9a-f]{40}$')
            self.assertIn(crop_classifiers.WEIGHTS, checkpoint.files)
            self.assertTrue(all(len(digest) == 64 for digest in checkpoint.files.values()))
            self.assertFalse(any(name.endswith(('.bin', '.pt', '.pth', '.pkl')) for name in checkpoint.files))


if __name__ == '__main__':
    unittest.main()
