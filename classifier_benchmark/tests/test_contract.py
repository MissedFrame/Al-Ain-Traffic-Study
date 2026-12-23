"""The benchmark file contract rejects anything a later tool could misread."""
from __future__ import annotations

import copy
import csv
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from classifier_benchmark import contract
from dataset_tools.capture_classes import load_capture_taxonomy
from dataset_tools.validation import MAX_JSON_BYTES


def example_manifest():
    return {
        'schema_version': 1,
        'dataset_id': 'example-clip',
        'source': {'file': 'data/media/example.mp4', 'sha256': 'a' * 64, 'license': 'CC-BY', 'attribution': 'Example author',
                   'frame_rate': 30.0, 'width': 1920, 'height': 1080},
        'tracker': {'name': 'fixture'},
        'tracks': [
            {'track_id': 't000001', 'views': [
                {'view_id': 'v0', 'frame_index': 10, 'box': [100, 200, 300, 400], 'crop': 'crops/t000001/v0.jpg'},
                {'view_id': 'v1', 'frame_index': 25, 'box': [120.5, 210, 330, 420], 'crop': 'crops/t000001/v1.jpg'}]},
            {'track_id': 't000002', 'views': [
                {'view_id': 'v0', 'frame_index': 40, 'box': [0, 0, 50, 60], 'crop': 'crops/t000002/v0.jpg'}]},
        ],
    }


def example_predictions():
    return {
        'schema_version': 1, 'dataset_id': 'example-clip', 'run_id': 'fixture-run', 'model': {'name': 'fixture'},
        'label_space': ['sedan', 'bus'],
        'tracks': {'t000001': [{'view_id': 'v0', 'label': 'sedan', 'score': 0.9, 'scores': {'sedan': 0.9, 'bus': 0.05}},
                               {'view_id': 'v1', 'label': 'bus', 'score': 0.4}]},
    }


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.manifest = example_manifest()

    def rejected(self, pattern):
        return self.assertRaisesRegex(ValueError, pattern)

    def test_round_trips_through_the_dataset_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            contract.write_manifest(Path(directory), self.manifest)
            self.assertEqual(contract.load_manifest(Path(directory)), self.manifest)
            self.assertEqual(sorted(path.name for path in Path(directory).iterdir()), ['manifest.json'])

    def test_indexes_views_by_track_and_view(self):
        self.assertEqual(contract.track_views(self.manifest)['t000001']['v1']['frame_index'], 25)

    def test_rejects_duplicate_tracks_and_views(self):
        duplicate_track = copy.deepcopy(self.manifest)
        duplicate_track['tracks'].append(copy.deepcopy(duplicate_track['tracks'][1]))
        with self.rejected('Duplicate track_id'):
            contract.validate_manifest(duplicate_track)
        self.manifest['tracks'][0]['views'][1]['view_id'] = 'v0'
        with self.rejected('duplicate view_id'):
            contract.validate_manifest(self.manifest)

    def test_rejects_an_inverted_box(self):
        self.manifest['tracks'][0]['views'][0]['box'] = [300, 200, 100, 400]
        with self.rejected('box must be'):
            contract.validate_manifest(self.manifest)

    def test_rejects_a_crop_path_that_leaves_the_dataset(self):
        for escaping in ('../outside.jpg', '/etc/passwd', 'crops\\t000001\\v0.jpg'):
            self.manifest['tracks'][0]['views'][0]['crop'] = escaping
            with self.rejected('crop'):
                contract.validate_manifest(self.manifest)

    def test_rejects_a_track_without_views(self):
        self.manifest['tracks'][1]['views'] = []
        with self.rejected('views must be a non-empty list'):
            contract.validate_manifest(self.manifest)


class PredictionTests(unittest.TestCase):
    def setUp(self):
        self.manifest = example_manifest()
        self.predictions = example_predictions()

    def rejected(self, pattern):
        return self.assertRaisesRegex(ValueError, pattern)

    def test_round_trips_under_the_run_identifier(self):
        with tempfile.TemporaryDirectory() as directory:
            written = contract.write_predictions(Path(directory), self.predictions, self.manifest)
            self.assertEqual(written, Path(directory) / 'predictions/fixture-run.json')
            self.assertEqual(contract.load_predictions(written, self.manifest), self.predictions)

    def test_reads_a_run_larger_than_the_default_json_bound(self):
        self.predictions['model']['padding'] = 'p' * (MAX_JSON_BYTES + 1)
        with tempfile.TemporaryDirectory() as directory:
            written = contract.write_predictions(Path(directory), self.predictions, self.manifest)
            self.assertGreater(written.stat().st_size, MAX_JSON_BYTES)
            self.assertEqual(contract.load_predictions(written, self.manifest), self.predictions)
            with patch.object(contract, 'MAX_BENCHMARK_JSON_BYTES', 1000), self.rejected('exceeds 1000 bytes'):
                contract.load_predictions(written, self.manifest)

    def test_a_view_without_a_prediction_is_allowed(self):
        self.predictions['tracks']['t000002'] = []
        contract.validate_predictions(self.predictions, self.manifest)

    def test_rejects_another_dataset(self):
        self.predictions['dataset_id'] = 'other-clip'
        with self.rejected('different dataset'):
            contract.validate_predictions(self.predictions, self.manifest)

    def test_rejects_unknown_tracks_views_and_labels(self):
        for mutate, pattern in (
            (lambda document: document['tracks'].update(t999999=[]), 'unknown track'),
            (lambda document: document['tracks']['t000001'][0].update(view_id='v9'), 'unknown view'),
            (lambda document: document['tracks']['t000001'][0].update(label='tractor'), 'outside label_space'),
            (lambda document: document['tracks']['t000001'][1].update(view_id='v0'), 'more than one prediction'),
            (lambda document: document['tracks']['t000001'][0].update(score=1.5), 'score must be within'),
            (lambda document: document['tracks']['t000001'][0].update(scores={'tractor': 0.5}), 'scores must map'),
        ):
            document = example_predictions()
            mutate(document)
            with self.rejected(pattern):
                contract.validate_predictions(document, self.manifest)

    def test_rejects_a_run_identifier_that_is_not_a_file_name(self):
        self.predictions['run_id'] = '../escape'
        with self.rejected('run_id'):
            contract.validate_predictions(self.predictions, self.manifest)


class LabelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.taxonomy = load_capture_taxonomy()

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'labeller.csv'
        self.manifest = example_manifest()

    def load(self, rows, columns=contract.LABEL_COLUMNS):
        with self.path.open('w', newline='', encoding='utf-8') as stream:
            writer = csv.writer(stream)
            writer.writerow(columns)
            writer.writerows(rows)
        return contract.load_labels(self.path, self.manifest, self.taxonomy)

    def test_reads_classified_and_unclassified_tracks(self):
        labels = self.load([('t000001', 'BUS', 'reviewed', '', ''),
                            ('t000002', '', 'unresolved', 'occlusion', 'behind a truck')])
        self.assertEqual(labels['t000001']['capture_class'], 'BUS')
        self.assertEqual(labels['t000002']['ambiguity_reason'], 'occlusion')

    def test_a_track_that_is_not_a_vehicle_needs_no_reason(self):
        self.assertEqual(self.load([('t000001', '', 'not_applicable', '', 'shadow')])['t000001']['status'], 'not_applicable')

    def test_rejects_rows_a_scorer_could_misread(self):
        for rows, pattern in (
            ([('t000001', 'LORRY', 'reviewed', '', '')], 'unknown capture class'),
            ([('t000001', 'BUS', 'unresolved', 'occlusion', '')], 'carries no capture class'),
            ([('t000001', 'BUS', 'reviewed', 'occlusion', '')], 'carries no ambiguity reason'),
            ([('t000001', '', 'unresolved', '', '')], 'needs a listed ambiguity reason'),
            ([('t000001', 'BUS', 'draft', '', '')], 'unknown status'),
            ([('t999999', 'BUS', 'reviewed', '', '')], 'unknown track'),
            ([('t000001', 'BUS', 'reviewed', '', ''), ('t000001', 'CAR', 'reviewed', '', '')], 'More than one label'),
        ):
            with self.assertRaisesRegex(ValueError, pattern):
                self.load(rows)

    def test_rejects_unexpected_columns(self):
        with self.assertRaisesRegex(ValueError, 'Label columns'):
            self.load([('t000001', 'BUS')], columns=('track_id', 'capture_class'))


if __name__ == '__main__':
    unittest.main()
