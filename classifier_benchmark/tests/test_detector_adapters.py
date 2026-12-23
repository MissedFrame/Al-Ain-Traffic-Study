"""Benchmark detector factories pin their downloads and keep the production predict path."""
from __future__ import annotations

from hashlib import sha256
from pathlib import Path
import re
import runpy
import tempfile
import unittest
from unittest.mock import patch

from classifier_benchmark import class_maps
from classifier_benchmark import detector_adapters as adapters
from dataset_tools.capture_classes import load_capture_taxonomy
from dataset_tools.validation import strict_json_object
from study_classification import uvh26_detector as production

PROJECT_ROOT = Path(__file__).resolve().parents[2]
BMD45_CLASS_MAP = PROJECT_ROOT / 'config/taxonomies/detector-class-maps/bmd45.json'
SPECIFICATIONS = (adapters.UVH26_X, adapters.BMD45_X)
SPEED_BENCHMARK = runpy.run_path(str(PROJECT_ROOT / 'scripts/benchmark-detector-speed.py'))


class SpecificationTests(unittest.TestCase):
    def test_every_download_is_pinned_to_a_commit_a_digest_and_a_size(self):
        for specification in SPECIFICATIONS:
            self.assertEqual({specification.checkpoint, specification.configuration, specification.labels},
                             set(specification.assets))
            for name, asset in specification.assets.items():
                with self.subTest(detector=specification.name, asset=name):
                    self.assertRegex(asset.revision, r'^[0-9a-f]{40}$')
                    self.assertRegex(asset.sha256, r'^[0-9a-f]{64}$')
                    self.assertGreater(asset.byte_count, 0)
                    self.assertEqual(asset.url, f'https://huggingface.co/{asset.repository}/resolve/'
                                                f'{asset.revision}/{asset.remote_path}?download=true')

    def test_each_model_has_its_own_directory_beside_the_production_assets(self):
        directories = [specification.directory for specification in SPECIFICATIONS]
        self.assertEqual(len(set(directories)), len(directories))
        for directory in directories:
            self.assertEqual(directory.parent, production.ASSET_DIRECTORY.parent)
            self.assertNotEqual(directory, production.ASSET_DIRECTORY)

    def test_class_identifiers_follow_each_published_annotation_scheme(self):
        self.assertEqual(adapters.class_identifiers(adapters.UVH26_X)[1], 'Hatchback')
        self.assertEqual(adapters.class_identifiers(adapters.UVH26_X)[14], 'Others')
        self.assertEqual(adapters.class_identifiers(adapters.BMD45_X)[0], 'Hatchback')
        self.assertEqual(adapters.class_identifiers(adapters.BMD45_X)[12], 'Van')
        self.assertEqual(adapters.class_identifiers(adapters.BMD45_X)[13], 'Other')
        self.assertEqual(len(adapters.class_identifiers(adapters.BMD45_X)), 14)
        self.assertEqual(len(adapters.BMD45_X.published_labels), 13)


class VerifiedCheckpointTests(unittest.TestCase):
    def test_serves_only_the_pinned_bytes(self):
        payload = b'test-weights'
        asset = adapters.Asset('owner/model', 'a' * 40, 'weights.pth', sha256(payload).hexdigest(), len(payload))
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'weights.pth'
            path.write_bytes(payload)
            with adapters.verified_checkpoint(path, asset) as stream:
                path.write_bytes(b'x' * len(payload))
                self.assertEqual(stream.read(), payload)
            for changed in (b'x' * len(payload), payload + b'x', payload[:-1]):
                path.write_bytes(changed)
                with self.assertRaisesRegex(RuntimeError, 'missing or changed'):
                    adapters.verified_checkpoint(path, asset)
            path.unlink()
            with self.assertRaisesRegex(RuntimeError, 'missing or changed'):
                adapters.verified_checkpoint(path, asset)


class FactoryTests(unittest.TestCase):
    def install(self, root, specification, *, changed=None):
        """Write fixture files and return a specification pinned to them."""
        assets = {}
        directory = root / specification.directory
        directory.mkdir(parents=True)
        for name, asset in specification.assets.items():
            payload = name.encode()
            (directory / name).write_bytes(b'changed' if name == changed else payload)
            assets[name] = adapters.Asset(asset.repository, asset.revision, asset.remote_path,
                                          sha256(payload).hexdigest(), len(payload))
        archive = root / production.ASSET_DIRECTORY / production.SOURCE_ARCHIVE
        archive.parent.mkdir(parents=True)
        archive.write_bytes(b'archive')
        return adapters.CheckpointSpecification(**{**vars(specification), 'assets': assets})

    def test_rejects_a_changed_configuration_or_label_file_before_loading_anything(self):
        for changed in (adapters.BMD45_X.configuration, adapters.BMD45_X.labels):
            with self.subTest(changed=changed), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                specification = self.install(root, adapters.BMD45_X, changed=changed)
                with (patch.object(production, 'SOURCE_ARCHIVE_HASH', sha256(b'archive').hexdigest()),
                      patch.object(adapters, 'RTDETRv2Detector') as constructor):
                    with self.assertRaisesRegex(RuntimeError, re.escape(f'asset missing or changed: {changed}')):
                        adapters.create_from_specification(specification, root, 'cpu')
                constructor.assert_not_called()

    def test_rejects_a_changed_source_archive_before_loading_anything(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            specification = self.install(root, adapters.UVH26_X)
            with patch.object(adapters, 'RTDETRv2Detector') as constructor:
                with self.assertRaisesRegex(RuntimeError, 'source archive is missing or changed'):
                    adapters.create_from_specification(specification, root, 'cpu')
            constructor.assert_not_called()

    def test_constructs_the_detector_once_every_small_asset_matches(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            specification = self.install(root, adapters.UVH26_X)
            with (patch.object(production, 'SOURCE_ARCHIVE_HASH', sha256(b'archive').hexdigest()),
                  patch.object(adapters, 'RTDETRv2Detector') as constructor):
                detector = adapters.create_from_specification(specification, root, 'cuda')
            constructor.assert_called_once_with(specification, root, 'cuda')
            self.assertIs(detector, constructor.return_value)

    def test_public_factories_bind_their_own_specification(self):
        root = Path('repository')
        for factory, specification in ((adapters.create_uvh26_x, adapters.UVH26_X),
                                       (adapters.create_bmd45_x, adapters.BMD45_X)):
            with patch.object(adapters, 'create_from_specification') as create:
                self.assertIs(factory(root, 'cpu'), create.return_value)
            create.assert_called_once_with(specification, root, 'cpu')

    def test_prediction_methods_are_the_production_ones(self):
        for method in ('predict', 'predict_query_aware', 'predict_query_evidence', '_predict', '_detections'):
            self.assertIs(getattr(adapters.RTDETRv2Detector, method), getattr(production.UVH26Detector, method))


class ClassMapTests(unittest.TestCase):
    def test_bmd45_map_covers_exactly_the_model_labels_with_known_capture_classes(self):
        class_map = strict_json_object(BMD45_CLASS_MAP)
        taxonomy = load_capture_taxonomy()
        capture_classes = {item['code'] for item in taxonomy['classes']}
        self.assertEqual(set(class_map), {'schema_version', 'detector', 'capture_taxonomy', 'labels'})
        self.assertEqual(class_map['schema_version'], 1)
        self.assertEqual(class_map['detector'], 'bmd45')
        self.assertEqual(class_map['capture_taxonomy'], taxonomy['version'])
        self.assertEqual(set(class_map['labels']), set(adapters.class_identifiers(adapters.BMD45_X).values()))
        for label, targets in class_map['labels'].items():
            with self.subTest(label=label):
                self.assertIsInstance(targets, list)
                self.assertEqual(len(set(targets)), len(targets))
                self.assertLessEqual(set(targets), capture_classes)
        self.assertEqual(class_map['labels']['Bicycle'], [])

    def test_benchmark_loader_accepts_the_map_for_every_model_label(self):
        class_map = class_maps.load_class_map(BMD45_CLASS_MAP, load_capture_taxonomy())
        class_map.require_label_space(adapters.class_identifiers(adapters.BMD45_X).values())
        self.assertEqual(class_map.candidates('Two-wheeler'), ('MOTORCYCLE',))


class SpeedBenchmarkTests(unittest.TestCase):
    def test_samples_sit_at_the_middle_of_equal_slices(self):
        self.assertEqual(SPEED_BENCHMARK['sample_seconds'](300.0, 3), [50.0, 150.0, 250.0])

    def test_batch_size_follows_the_production_rule(self):
        self.assertEqual(SPEED_BENCHMARK['production_batch_size'](1920, 1080), 4)
        self.assertEqual(SPEED_BENCHMARK['production_batch_size'](640, 480), 8)
        self.assertEqual(SPEED_BENCHMARK['production_batch_size'](3840, 2160), 1)

    def test_latency_summary_reports_median_and_95th_percentile(self):
        summary = SPEED_BENCHMARK['latency_summary']([0.010] * 19 + [0.110])
        self.assertEqual(summary['median_milliseconds_per_frame'], 10.0)
        self.assertEqual(summary['percentile_95_milliseconds_per_frame'], 15.0)
        self.assertEqual(summary['frames_per_second_at_median'], 100.0)

    def test_factory_is_loaded_by_dotted_path(self):
        load_factory = SPEED_BENCHMARK['load_factory']
        self.assertIs(load_factory('classifier_benchmark.detector_adapters:create_bmd45_x'), adapters.create_bmd45_x)
        for malformed in ('classifier_benchmark.detector_adapters', ':create_bmd45_x', 'module:'):
            with self.assertRaises(ValueError):
                load_factory(malformed)


if __name__ == '__main__':
    unittest.main()
