"""Tests for the SigLIP 2 prompt file, class scores, letterbox and checkpoint verification."""
import copy
import hashlib
import json
import math
from pathlib import Path
import tempfile
import unittest

from PIL import Image

from dataset_tools.capture_classes import load_capture_taxonomy
from study_classification import zero_shot_scorer

TAXONOMY = load_capture_taxonomy()
CAPTURE_CODES = [item['code'] for item in TAXONOMY['classes']]


class PromptFileTests(unittest.TestCase):
    def setUp(self):
        self.document = json.loads(zero_shot_scorer.DEFAULT_PROMPTS.read_text(encoding='utf-8'))

    def loaded(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'prompts.json'
            path.write_text(json.dumps(self.document), encoding='utf-8')
            return zero_shot_scorer.load_prompts(path, TAXONOMY)

    def rejected(self, pattern):
        with self.assertRaisesRegex(ValueError, pattern):
            self.loaded()

    def test_the_shipped_prompts_describe_every_capture_class_several_times(self):
        prompts = zero_shot_scorer.load_prompts(zero_shot_scorer.DEFAULT_PROMPTS, TAXONOMY)
        self.assertEqual(list(prompts['classes']), CAPTURE_CODES)
        self.assertEqual(prompts['sha256'], hashlib.sha256(zero_shot_scorer.DEFAULT_PROMPTS.read_bytes()).hexdigest())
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


class ContestFileTests(unittest.TestCase):
    def setUp(self):
        self.document = json.loads(zero_shot_scorer.DEFAULT_CONTESTS.read_text(encoding='utf-8'))

    def loaded(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'contests.json'
            path.write_text(json.dumps(self.document), encoding='utf-8')
            return zero_shot_scorer.load_contests(path, TAXONOMY)

    def rejected(self, pattern):
        with self.assertRaisesRegex(ValueError, pattern):
            self.loaded()

    def test_the_shipped_contests_name_background_and_the_truck_type_answers(self):
        contests = zero_shot_scorer.load_contests(zero_shot_scorer.DEFAULT_CONTESTS, TAXONOMY)
        self.assertEqual(contests['sha256'], hashlib.sha256(zero_shot_scorer.DEFAULT_CONTESTS.read_bytes()).hexdigest())
        self.assertEqual(list(contests['truck_type']), ['ARTICULATED_TRUCK', 'RIGID_TRUCK_AXLES_NOT_VISIBLE', 'VAN', 'BUS'])
        prompts = zero_shot_scorer.load_prompts(zero_shot_scorer.DEFAULT_PROMPTS, TAXONOMY)
        self.assertEqual(contests['templates'], prompts['templates'])
        for texts in (contests['background'], *contests['truck_type'].values()):
            self.assertGreaterEqual(len(texts), 6)
            self.assertTrue(all('{}' not in text and text == text.lower() for text in texts))

    def test_every_template_is_combined_with_every_description(self):
        self.document['templates'] = ['a photo of {}.', 'a view from above of {}.']
        self.document['background'] = ['an empty road', 'a kerb']
        self.document['truck_type']['BUS'] = ['a long bus', 'a coach']
        loaded = self.loaded()
        self.assertEqual(loaded['background'], ['a photo of an empty road.', 'a view from above of an empty road.',
                                                'a photo of a kerb.', 'a view from above of a kerb.'])
        self.assertEqual(loaded['truck_type']['BUS'], ['a photo of a long bus.', 'a view from above of a long bus.',
                                                       'a photo of a coach.', 'a view from above of a coach.'])

    def test_rejects_an_answer_that_is_not_a_capture_class_and_a_contest_with_one_answer(self):
        self.document['truck_type']['TRAM'] = ['a tram on rails', 'a street car']
        self.rejected('each a capture class')
        self.document['truck_type'] = {'VAN': ['a van', 'a panel van']}
        self.rejected('at least two answers')

    def test_rejects_too_few_descriptions(self):
        self.document['background'] = ['an empty road']
        self.rejected('background descriptions must list at least 2')
        self.document['background'] = ['an empty road', 'a kerb']
        self.document['truck_type']['VAN'] = ['a van']
        self.rejected('VAN descriptions must list at least 2')

    def test_rejects_one_description_shared_by_two_answers_or_by_an_answer_and_the_background(self):
        shared = copy.deepcopy(self.document)
        self.document['truck_type']['VAN'][0] = self.document['truck_type']['BUS'][0]
        self.rejected('share a description')
        self.document = shared
        self.document['truck_type']['VAN'][0] = self.document['background'][0]
        self.rejected('VAN and background share a description')

    def test_rejects_a_bad_template_text_in_capitals_and_another_taxonomy(self):
        for change, pattern in (({'templates': ['a photo of a vehicle.']}, 'placeholder'),
                                ({'background': ['An empty road', 'a kerb']}, 'lower case'),
                                ({'taxonomy_version': 'alain-lvmvhv-mc-v1-draft'}, 'different taxonomy'),
                                ({'schema_version': 2}, 'schema_version')):
            saved = copy.deepcopy(self.document)
            self.document.update(change)
            with self.subTest(change=change):
                self.rejected(pattern)
            self.document = saved


class ScoreTests(unittest.TestCase):
    def test_a_class_logit_is_the_mean_of_its_prompt_logits_in_label_order(self):
        logits = zero_shot_scorer.class_logits([2.0, 4.0, -3.0, -5.0], ['BUS', 'BUS', 'CAR', 'CAR'], ['CAR', 'BUS'])
        self.assertEqual(logits, {'CAR': -4.0, 'BUS': 3.0})

    def test_a_class_score_is_the_sigmoid_of_its_mean_prompt_logit(self):
        scores = zero_shot_scorer.class_scores([2.0, 4.0, -3.0, -5.0], ['BUS', 'BUS', 'CAR', 'CAR'], ['CAR', 'BUS'])
        self.assertEqual(list(scores), ['CAR', 'BUS'])
        self.assertAlmostEqual(scores['BUS'], 1 / (1 + math.exp(-3.0)))
        self.assertAlmostEqual(scores['CAR'], 1 / (1 + math.exp(4.0)))

    def test_scores_are_independent_and_do_not_share_a_total_of_one(self):
        nothing_matches = zero_shot_scorer.class_scores([-9.0, -8.0], ['CAR', 'BUS'], ['CAR', 'BUS'])
        both_match = zero_shot_scorer.class_scores([6.0, 5.0], ['CAR', 'BUS'], ['CAR', 'BUS'])
        self.assertLess(sum(nothing_matches.values()), 0.001)
        self.assertGreater(sum(both_match.values()), 1.9)

    def test_extreme_logits_stay_within_zero_and_one(self):
        scores = zero_shot_scorer.class_scores([-2000.0, 2000.0], ['CAR', 'BUS'], ['CAR', 'BUS'])
        self.assertEqual(scores, {'CAR': 0.0, 'BUS': 1.0})

    def test_rejects_a_class_without_a_prompt_and_a_logit_that_is_not_finite(self):
        with self.assertRaisesRegex(ValueError, 'Every class needs'):
            zero_shot_scorer.class_scores([1.0], ['CAR'], ['CAR', 'BUS'])
        with self.assertRaisesRegex(ValueError, 'not finite'):
            zero_shot_scorer.class_scores([float('nan'), 1.0], ['CAR', 'BUS'], ['CAR', 'BUS'])


class LetterboxTests(unittest.TestCase):
    def test_letterbox_keeps_the_whole_crop_at_its_proportions(self):
        fill = (10, 200, 10)
        square = zero_shot_scorer.letterbox(Image.new('RGB', (200, 50), (250, 250, 250)), 64, fill)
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
        self.checkpoint = zero_shot_scorer.Checkpoint(
            name='fixture-model', repository='example/fixture', revision='0' * 40, license='Apache-2.0', input_side=32,
            embedding='fixture', files={zero_shot_scorer.WEIGHTS: hashlib.sha256(b'weights').hexdigest(),
                                        'config.json': hashlib.sha256(b'{}').hexdigest()})
        directory = self.checkpoint.directory(self.root)
        directory.mkdir(parents=True)
        (directory / zero_shot_scorer.WEIGHTS).write_bytes(b'weights')
        (directory / 'config.json').write_bytes(b'{}')

    def test_accepts_exactly_the_pinned_files(self):
        self.assertEqual(zero_shot_scorer.verify_checkpoint(self.checkpoint, self.root), self.checkpoint.directory(self.root))

    def test_rejects_changed_weights(self):
        (self.checkpoint.directory(self.root) / zero_shot_scorer.WEIGHTS).write_bytes(b'other weights')
        with self.assertRaisesRegex(ValueError, 'differs from the pinned SHA-256'):
            zero_shot_scorer.verify_checkpoint(self.checkpoint, self.root)

    def test_rejects_a_file_outside_the_pinned_snapshot(self):
        (self.checkpoint.directory(self.root) / 'pytorch_model.bin').write_bytes(b'pickle')
        with self.assertRaisesRegex(ValueError, 'outside the pinned snapshot: pytorch_model.bin'):
            zero_shot_scorer.verify_checkpoint(self.checkpoint, self.root)

    def test_reports_a_checkpoint_that_was_never_installed(self):
        with self.assertRaisesRegex(ValueError, 'setup-crop-classifiers.py'):
            zero_shot_scorer.verify_checkpoint(zero_shot_scorer.SIGLIP2, self.root)


if __name__ == '__main__':
    unittest.main()
