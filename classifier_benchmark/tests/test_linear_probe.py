"""Grouping, rare classes and written predictions of the linear probe, on small synthetic embeddings."""
from __future__ import annotations

from collections import defaultdict
import csv
import importlib.util
from pathlib import Path
import tempfile
import unittest

from classifier_benchmark import contract
from dataset_tools.capture_classes import load_capture_taxonomy

PROBE_RUNTIME = all(importlib.util.find_spec(name) is not None for name in ('numpy', 'sklearn', 'PIL'))
if PROBE_RUNTIME:
    import numpy
    from PIL import Image

    from classifier_benchmark import linear_probe

TAXONOMY = load_capture_taxonomy()
CAPTURE_CODES = [item['code'] for item in TAXONOMY['classes']]
DIMENSIONS = 8


def synthetic_views(tracks_per_class, *, dataset_id='site-a', views_per_track=3, seed=7):
    """Well separated classes: every class sits on its own axis and each view adds a little noise."""
    generator = numpy.random.default_rng(seed)
    features, class_codes, track_ids, view_ids = [], [], [], []
    for code, track_count in tracks_per_class.items():
        centre = numpy.zeros(DIMENSIONS)
        centre[CAPTURE_CODES.index(code) % DIMENSIONS] = 5.0
        for track_number in range(track_count):
            for view_number in range(views_per_track):
                features.append(centre + generator.normal(scale=0.3, size=DIMENSIONS))
                class_codes.append(code)
                track_ids.append(f'{code.lower()}-{track_number:03d}')
                view_ids.append(f'v{view_number}')
    return linear_probe.ProbeViews(features=numpy.asarray(features, dtype=numpy.float32), class_codes=class_codes,
                                   dataset_ids=[dataset_id] * len(class_codes), track_ids=track_ids, view_ids=view_ids)


def joined(*parts):
    return linear_probe.ProbeViews(
        features=numpy.concatenate([part.features for part in parts]),
        class_codes=[code for part in parts for code in part.class_codes],
        dataset_ids=[dataset_id for part in parts for dataset_id in part.dataset_ids],
        track_ids=[track_id for part in parts for track_id in part.track_ids],
        view_ids=[view_id for part in parts for view_id in part.view_ids])


@unittest.skipUnless(PROBE_RUNTIME, 'needs NumPy, scikit-learn and Pillow from .toolchain/crop-classifiers/.venv')
class FoldTests(unittest.TestCase):
    def test_no_track_has_views_in_two_folds(self):
        views = synthetic_views({'CAR': 20, 'VAN': 9, 'BUS': 6})
        folds, folds_used = linear_probe.fold_assignment(views, folds=5, seed=0, leave_one_dataset_out=False)
        self.assertEqual(folds_used, 5)
        self.assertEqual(sorted(set(folds.tolist())), [0, 1, 2, 3, 4])
        folds_of_track = defaultdict(set)
        for group, fold in zip(views.groups, folds.tolist(), strict=True):
            folds_of_track[group].add(fold)
        self.assertEqual(len(folds_of_track), 35)
        self.assertTrue(all(len(held) == 1 for held in folds_of_track.values()))

    def test_tracks_with_the_same_identifier_at_two_sites_stay_separate_vehicles(self):
        views = joined(synthetic_views({'CAR': 4}, dataset_id='site-a'), synthetic_views({'CAR': 4}, dataset_id='site-b'))
        self.assertEqual(len(set(views.groups)), 8)

    def test_every_fold_spreads_a_class_that_has_enough_tracks(self):
        views = synthetic_views({'CAR': 20, 'BUS': 5})
        folds, _ = linear_probe.fold_assignment(views, folds=5, seed=3, leave_one_dataset_out=False)
        bus_folds = {fold for code, fold in zip(views.class_codes, folds.tolist(), strict=True) if code == 'BUS'}
        self.assertEqual(bus_folds, {0, 1, 2, 3, 4})

    def test_fewer_tracks_than_folds_uses_one_fold_per_track(self):
        views = synthetic_views({'CAR': 2, 'VAN': 1})
        folds, folds_used = linear_probe.fold_assignment(views, folds=5, seed=0, leave_one_dataset_out=False)
        self.assertEqual(folds_used, 3)
        self.assertEqual(len(set(folds.tolist())), 3)

    def test_a_single_track_cannot_be_cross_validated(self):
        with self.assertRaisesRegex(ValueError, 'at least two labelled tracks'):
            linear_probe.fold_assignment(synthetic_views({'CAR': 1}), folds=5, seed=0, leave_one_dataset_out=False)

    def test_leave_one_dataset_out_holds_each_site_out_whole(self):
        views = joined(synthetic_views({'CAR': 4, 'VAN': 4}, dataset_id='site-a'),
                       synthetic_views({'CAR': 3, 'VAN': 5}, dataset_id='site-b'),
                       synthetic_views({'CAR': 6}, dataset_id='site-c'))
        folds, folds_used = linear_probe.fold_assignment(views, folds=5, seed=0, leave_one_dataset_out=True)
        self.assertEqual(folds_used, 3)
        sites_of_fold = defaultdict(set)
        for dataset_id, fold in zip(views.dataset_ids, folds.tolist(), strict=True):
            sites_of_fold[fold].add(dataset_id)
        self.assertEqual(sorted(sorted(sites) for sites in sites_of_fold.values()), [['site-a'], ['site-b'], ['site-c']])

    def test_leave_one_dataset_out_needs_two_datasets(self):
        with self.assertRaisesRegex(ValueError, 'at least two datasets'):
            linear_probe.fold_assignment(synthetic_views({'CAR': 6}), folds=5, seed=0, leave_one_dataset_out=True)


@unittest.skipUnless(PROBE_RUNTIME, 'needs NumPy, scikit-learn and Pillow from .toolchain/crop-classifiers/.venv')
class WeightTests(unittest.TestCase):
    def test_every_class_and_every_track_within_a_class_weighs_the_same(self):
        class_codes = ['CAR'] * 7 + ['BUS'] * 2
        groups = ['a/c1'] * 3 + ['a/c2'] * 1 + ['a/c3'] * 3 + ['a/b1'] * 2
        weights = linear_probe.track_balanced_weights(class_codes, groups)
        per_class, per_track = defaultdict(float), defaultdict(float)
        for weight, code, group in zip(weights.tolist(), class_codes, groups, strict=True):
            per_class[code] += weight
            per_track[group] += weight
        self.assertAlmostEqual(per_class['CAR'], per_class['BUS'])
        self.assertAlmostEqual(per_track['a/c1'], per_track['a/c2'])
        self.assertAlmostEqual(per_track['a/c2'], per_track['a/c3'])
        self.assertAlmostEqual(per_track['a/b1'], 3 * per_track['a/c1'])
        self.assertAlmostEqual(sum(weights.tolist()), 4.0)


@unittest.skipUnless(PROBE_RUNTIME, 'needs NumPy, scikit-learn and Pillow from .toolchain/crop-classifiers/.venv')
class CrossValidationTests(unittest.TestCase):
    def run_probe(self, views, **settings):
        settings = {'folds': 5, 'seed': 0, 'minimum_tracks_per_class': 3, 'inverse_regularisation': 1.0,
                    'leave_one_dataset_out': False, **settings}
        return linear_probe.cross_validate(views, CAPTURE_CODES, **settings)

    def test_separable_classes_are_recovered_on_held_out_tracks(self):
        views = synthetic_views({'CAR': 20, 'VAN': 8, 'BUS': 5})
        outcome = self.run_probe(views)
        self.assertTrue(outcome.predicted.all())
        numpy.testing.assert_allclose(outcome.probabilities.sum(axis=1), 1.0, atol=1e-6)
        predicted = [CAPTURE_CODES[index] for index in outcome.probabilities.argmax(axis=1)]
        self.assertEqual(predicted, views.class_codes)
        summary = outcome.report['view_level_out_of_fold']
        self.assertEqual(summary['views'], 99)
        self.assertEqual(summary['correct'], 99)
        self.assertEqual(summary['per_class']['BUS'], {'views': 15, 'correct': 15})

    def test_a_rare_class_is_reported_kept_in_the_evaluation_and_never_trained(self):
        views = synthetic_views({'CAR': 12, 'VAN': 12, 'BUS': 1, 'MOTORCYCLE': 2})
        outcome = self.run_probe(views)
        report = outcome.report
        self.assertEqual(report['trained_classes'], ['CAR', 'VAN'])
        self.assertEqual(report['classes_with_too_few_tracks'], {'MOTORCYCLE': 2, 'BUS': 1})
        self.assertEqual(report['classes_without_tracks'],
                         [code for code in CAPTURE_CODES if code not in ('CAR', 'VAN', 'BUS', 'MOTORCYCLE')])
        self.assertEqual(report['labelled_tracks_per_class']['BUS'], 1)
        rare = numpy.asarray([code in ('BUS', 'MOTORCYCLE') for code in views.class_codes])
        self.assertTrue(outcome.predicted[rare].all())
        untrained_columns = [CAPTURE_CODES.index(code) for code in ('BUS', 'MOTORCYCLE')]
        self.assertEqual(float(outcome.probabilities[:, untrained_columns].max()), 0.0)
        self.assertEqual(report['view_level_out_of_fold']['per_class']['BUS'], {'views': 3, 'correct': 0})
        self.assertEqual(report['view_level_out_of_fold']['views'], len(views.class_codes))

    def test_no_class_with_enough_tracks_is_reported_as_an_error(self):
        with self.assertRaisesRegex(ValueError, 'No capture class has at least 3 labelled tracks'):
            self.run_probe(synthetic_views({'CAR': 2, 'VAN': 2}))

    def test_a_training_fold_with_a_single_class_predicts_that_class(self):
        views = joined(synthetic_views({'CAR': 5}, dataset_id='site-a'),
                       synthetic_views({'CAR': 4, 'VAN': 4}, dataset_id='site-b'))
        outcome = self.run_probe(views, leave_one_dataset_out=True)
        held_out_site_b = numpy.asarray([dataset_id == 'site-b' for dataset_id in views.dataset_ids])
        self.assertTrue(outcome.predicted.all())
        self.assertTrue((outcome.probabilities[held_out_site_b, CAPTURE_CODES.index('CAR')] == 1.0).all())
        fold = next(fold for fold in outcome.report['folds'] if fold['held_out_datasets'] == ['site-b'])
        self.assertEqual(fold['classes_in_training'], ['CAR'])
        self.assertEqual(fold['trained_classes_missing_from_training'], ['VAN'])

    def test_a_fold_with_nothing_to_train_on_leaves_its_views_unpredicted_and_counted(self):
        views = joined(synthetic_views({'CAR': 5, 'VAN': 5}, dataset_id='site-a'),
                       synthetic_views({'BUS': 2}, dataset_id='site-b'))
        outcome = self.run_probe(views, leave_one_dataset_out=True)
        held_out_site_a = numpy.asarray([dataset_id == 'site-a' for dataset_id in views.dataset_ids])
        self.assertFalse(outcome.predicted[held_out_site_a].any())
        self.assertTrue(outcome.predicted[~held_out_site_a].all())
        self.assertEqual(outcome.report['views_without_a_prediction'], 30)

    def test_the_held_out_tracks_never_reach_the_head_that_predicts_them(self):
        views = synthetic_views({'CAR': 10, 'VAN': 10})
        views.features[:] = 0.0
        marked = [index for index, track_id in enumerate(views.track_ids) if track_id == 'van-000']
        views.features[marked, 0] = 100.0
        outcome = self.run_probe(views)
        self.assertLess(float(outcome.probabilities[marked, CAPTURE_CODES.index('VAN')].max()), 0.75)


@unittest.skipUnless(PROBE_RUNTIME, 'needs NumPy, scikit-learn and Pillow from .toolchain/crop-classifiers/.venv')
class DatasetTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        classes = ['CAR'] * 8 + ['PICKUP'] * 6 + ['BUS'] * 1
        self.classes = {f't{number:06d}': code for number, code in enumerate(classes, start=1)}
        tracks = []
        for track_id in [*self.classes, 't000098', 't000099']:
            views = [{'view_id': f'v{view}', 'frame_index': view, 'box': [0, 0, 10, 10], 'crop': f'crops/{track_id}/v{view}.jpg'}
                     for view in range(2)]
            tracks.append({'track_id': track_id, 'views': views})
        contract.write_manifest(self.directory, {
            'schema_version': 1, 'dataset_id': 'site-a',
            'source': {'file': 'example.mp4', 'sha256': 'a' * 64, 'license': 'CC-BY', 'attribution': 'Example author',
                       'frame_rate': 30.0, 'width': 1920, 'height': 1080},
            'tracker': {'name': 'fixture'}, 'tracks': tracks})
        self.manifest = contract.load_manifest(self.directory)
        generator = numpy.random.default_rng(11)
        self.view_keys, embeddings, crop_hashes = [], [], []
        for shade, track in enumerate(self.manifest['tracks']):
            for view in track['views']:
                path = self.directory / view['crop']
                path.parent.mkdir(parents=True, exist_ok=True)
                Image.new('RGB', (12, 12), (shade, shade, shade)).save(path)
                centre = numpy.zeros(DIMENSIONS)
                centre[CAPTURE_CODES.index(self.classes.get(track['track_id'], 'CAR'))] = 5.0
                embeddings.append(centre + generator.normal(scale=0.3, size=DIMENSIONS))
                self.view_keys.append((track['track_id'], view['view_id']))
                crop_hashes.append(linear_probe.file_sha256(path))
        self.embeddings = numpy.asarray(embeddings, dtype=numpy.float32)
        linear_probe.save_embeddings(self.directory, 'fixture-model', views=self.view_keys, embeddings=self.embeddings,
                                     crop_sha256=crop_hashes, provenance={'name': 'fixture-model', 'weights_sha256': 'b' * 64})
        self.labels_path = self.directory / 'labels' / 'reviewer.csv'
        self.labels_path.parent.mkdir()
        with self.labels_path.open('w', newline='', encoding='utf-8') as stream:
            writer = csv.writer(stream)
            writer.writerow(contract.LABEL_COLUMNS)
            for track_id, code in self.classes.items():
                writer.writerow([track_id, code, 'reviewed', '', ''])
            writer.writerow(['t000098', '', 'unresolved', 'occlusion', ''])

    def source(self):
        return linear_probe.LabelledSource(
            manifest=self.manifest, table=linear_probe.load_embeddings(self.directory, 'fixture-model', self.manifest),
            labels=contract.load_labels(self.labels_path, self.manifest, TAXONOMY))

    def test_the_cache_returns_what_was_stored(self):
        table = linear_probe.load_embeddings(self.directory, 'fixture-model', self.manifest)
        self.assertEqual(table.views, self.view_keys)
        numpy.testing.assert_array_equal(table.embeddings, self.embeddings)
        self.assertEqual(table.provenance, {'name': 'fixture-model', 'weights_sha256': 'b' * 64})
        self.assertEqual(sorted(path.name for path in (self.directory / 'embeddings').iterdir()), ['fixture-model.npz'])

    def test_a_cache_older_than_a_crop_is_refused(self):
        Image.new('RGB', (12, 12), (255, 0, 0)).save(self.directory / 'crops/t000003/v1.jpg')
        with self.assertRaisesRegex(ValueError, 'no longer match'):
            linear_probe.load_embeddings(self.directory, 'fixture-model', self.manifest)

    def test_a_cache_for_other_views_is_refused(self):
        self.manifest['tracks'][0]['views'].pop()
        with self.assertRaisesRegex(ValueError, 'no longer match'):
            linear_probe.load_embeddings(self.directory, 'fixture-model', self.manifest)

    def test_a_missing_cache_names_the_script_that_writes_it(self):
        with self.assertRaisesRegex(ValueError, 'benchmark-embed-crops.py'):
            linear_probe.load_embeddings(self.directory, 'another-model', self.manifest)

    def test_one_track_label_reaches_all_its_views_and_unlabelled_tracks_are_counted(self):
        views, coverage = linear_probe.collect_labelled_views([self.source()])
        self.assertEqual(len(views.class_codes), 30)
        self.assertEqual(sorted(set(views.track_ids)), sorted(self.classes))
        for track_id, code in zip(views.track_ids, views.class_codes, strict=True):
            self.assertEqual(code, self.classes[track_id])
        self.assertEqual(coverage, {'site-a': {'tracks': 17, 'classified': 15, 'unresolved': 1, 'not_applicable': 0,
                                               'without_a_label_row': 1}})

    def test_out_of_fold_predictions_are_written_in_the_contract_format(self):
        views, _ = linear_probe.collect_labelled_views([self.source()])
        outcome = linear_probe.cross_validate(views, CAPTURE_CODES, folds=5, seed=0, minimum_tracks_per_class=3,
                                              inverse_regularisation=1.0, leave_one_dataset_out=False)
        predictions = linear_probe.probe_predictions(self.manifest, views, outcome, run_id='fixture-model-linear-probe',
                                                     label_space=CAPTURE_CODES, model={'name': 'fixture-model'})
        written = contract.write_predictions(self.directory, predictions, self.manifest)
        stored = contract.load_predictions(written, self.manifest)
        self.assertEqual(written, self.directory / 'predictions' / 'fixture-model-linear-probe.json')
        self.assertEqual(stored['label_space'], CAPTURE_CODES)
        self.assertEqual(sorted(stored['tracks']), sorted(self.classes))
        for track_id, entries in stored['tracks'].items():
            self.assertEqual([entry['view_id'] for entry in entries], ['v0', 'v1'])
            for entry in entries:
                self.assertEqual(list(entry['scores']), CAPTURE_CODES)
                self.assertAlmostEqual(sum(entry['scores'].values()), 1.0, places=5)
                self.assertEqual(entry['score'], entry['scores'][entry['label']])
                if self.classes[track_id] == 'BUS':
                    self.assertIn(entry['label'], ('CAR', 'PICKUP'))
                    self.assertEqual(entry['scores']['BUS'], 0.0)
                else:
                    self.assertEqual(entry['label'], self.classes[track_id])

    def test_predictions_cover_only_the_dataset_they_are_written_for(self):
        views, _ = linear_probe.collect_labelled_views([self.source()])
        other_site = linear_probe.ProbeViews(features=views.features, class_codes=views.class_codes,
                                             dataset_ids=['site-b'] * len(views.class_codes), track_ids=views.track_ids,
                                             view_ids=views.view_ids)
        both = joined(views, other_site)
        outcome = linear_probe.cross_validate(both, CAPTURE_CODES, folds=2, seed=0, minimum_tracks_per_class=3,
                                              inverse_regularisation=1.0, leave_one_dataset_out=True)
        predictions = linear_probe.probe_predictions(self.manifest, both, outcome, run_id='fixture', label_space=CAPTURE_CODES,
                                                     model={'name': 'fixture-model'})
        self.assertEqual(sum(len(entries) for entries in predictions['tracks'].values()), 30)
        contract.validate_predictions(predictions, self.manifest)


if __name__ == '__main__':
    unittest.main()
