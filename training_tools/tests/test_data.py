"""Whole-vehicle preprocessing, frozen-input and sealed-test behavior."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import cv2
import numpy as np
import torch

from training_tools.tests.fixtures import make_video_fixture, snapshot_files


class PreprocessingTests(unittest.TestCase):
    def prepare(self, frame, bbox, **kwargs):
        from training_tools.data import Preprocessing, preprocess_bgr
        return preprocess_bgr(frame, bbox, Preprocessing(**kwargs))

    def test_explicit_bgr_to_rgb_and_fp32_chw_range(self):
        frame = np.zeros((32, 32, 3), np.uint8)
        frame[:] = (10, 20, 240)
        result = self.prepare(frame, [0, 0, 32, 32], input_size=64, margin=0)
        self.assertEqual(tuple(result.shape), (3, 64, 64))
        self.assertEqual(result.dtype, torch.float32)
        self.assertEqual(result.device.type, 'cpu')
        self.assertTrue(torch.isfinite(result).all())
        torch.testing.assert_close(result[:, 32, 32], torch.tensor([240, 20, 10]) / 255)
        self.assertGreaterEqual(float(result.min()), 0)
        self.assertLessEqual(float(result.max()), 1)

    def test_wide_vehicle_keeps_both_ends_with_letterbox_padding(self):
        frame = np.zeros((20, 100, 3), np.uint8)
        frame[:, :10] = (0, 0, 255)
        frame[:, -10:] = (255, 0, 0)
        result = self.prepare(frame, [0, 0, 100, 20], input_size=64, margin=0)
        self.assertGreater(float(result[0, 32, 2]), 0.9)
        self.assertGreater(float(result[2, 32, 61]), 0.9)
        torch.testing.assert_close(result[:, 0, 32], torch.full((3,), 114 / 255))

    def test_tall_vehicle_keeps_top_and_bottom(self):
        frame = np.zeros((100, 20, 3), np.uint8)
        frame[:10] = (0, 255, 0)
        frame[-10:] = (0, 0, 255)
        result = self.prepare(frame, [0, 0, 20, 100], input_size=64, margin=0)
        self.assertGreater(float(result[1, 2, 32]), 0.9)
        self.assertGreater(float(result[0, 61, 32]), 0.9)

    def test_margin_clips_at_source_border_and_is_deterministic(self):
        frame = np.arange(32 * 48 * 3, dtype=np.uint8).reshape(32, 48, 3)
        before = frame.copy()
        first = self.prepare(frame, [0, 0, 48, 32], input_size=64, margin=0.1)
        second = self.prepare(frame, [0, 0, 48, 32], input_size=64, margin=0.1)
        self.assertTrue(torch.equal(first, second))
        np.testing.assert_array_equal(frame, before)

    def test_invalid_boxes_and_frame_types_fail(self):
        frame = np.zeros((32, 32, 3), np.uint8)
        bad = ([0, 0, 0, 5], [10, 0, 2, 8], [-1, 0, 20, 20],
               [0, 0, 33, 32], [0, 0, float('nan'), 10], [0, 0, float('inf'), 10],
               [0, 0, True, 10], [0, 1, 2], None)
        for bbox in bad:
            with self.subTest(bbox=bbox), self.assertRaises((ValueError, TypeError)):
                self.prepare(frame, bbox, input_size=64)
        for wrong in (np.zeros((32, 32), np.uint8), np.zeros((32, 32, 3), np.float32),
                      np.zeros((0, 32, 3), np.uint8)):
            with self.subTest(shape=wrong.shape), self.assertRaises((ValueError, TypeError)):
                self.prepare(wrong, [0, 0, 20, 20], input_size=64)

    def test_invalid_preprocessing_settings_fail(self):
        from training_tools.data import Preprocessing
        for settings in ({'input_size': 63}, {'input_size': True}, {'margin': -0.1},
                         {'margin': float('nan')}, {'pad_value': 256}, {'frame_cache_bytes': -1}):
            with self.subTest(settings=settings), self.assertRaises((ValueError, TypeError)):
                Preprocessing(**settings)


class FrozenDataTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='cpu-training-test-only-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'dataset'
        self.fx = make_video_fixture(self.root)

    def gate(self, **kwargs):
        from training_tools.gates import prepare_training
        return prepare_training(self.root, **kwargs)

    def test_frozen_reviewed_sources_prepare_exploratory_only_without_writes(self):
        before = snapshot_files(self.root)
        report = self.gate()
        self.assertTrue(report['valid'], report)
        self.assertEqual(len(report['rows_train']), 8)
        self.assertEqual(len(report['rows_validation']), 8)
        self.assertFalse(any(row['split'] == 'test' for row in
            report['rows_train'] + report['rows_validation']))
        self.assertEqual(snapshot_files(self.root), before)
        self.assertFalse(report.get('release_approved', False))

    def test_missing_freeze_or_changed_media_is_rejected(self):
        lock = self.root / 'dataset_lock.json'
        saved = lock.read_bytes()
        lock.unlink()
        self.assertFalse(self.gate()['valid'])
        lock.write_bytes(saved)
        path = self.root / self.fx.p1.assets[0]['relative_path']
        with path.open('ab') as output:
            output.write(b'TAMPERED')
        self.assertFalse(self.gate()['valid'])

    def test_rights_and_review_changes_fail_frozen_gate(self):
        path = self.root / 'permissions.jsonl'
        original = path.read_bytes()
        permission = json.loads(path.read_text())
        permission['status'] = 'pending'
        path.write_text(json.dumps(permission) + '\n')
        self.assertFalse(self.gate()['valid'])
        path.write_bytes(original)
        with (self.root / 'annotations/adjudication.jsonl').open('ab') as output:
            output.write(b' ')
        self.assertFalse(self.gate()['valid'])

    def test_training_sampler_counts_groups_not_repeated_views(self):
        from training_tools.data import GroupCropDataset, Preprocessing
        report = self.gate()
        self.assertTrue(report['valid'], report)
        rows = report['rows_train']
        dataset = GroupCropDataset(self.root, rows, report['assets'],
            Preprocessing(input_size=64), training=True, seed=9)
        self.addCleanup(dataset.close)
        self.assertEqual(len(dataset), 4)
        observed = [dataset[index] for index in range(len(dataset))]
        self.assertEqual(len({item[2] for item in observed}), 4)
        self.assertEqual(sorted(item[1] for item in observed), [0, 1, 2, 3])
        dataset.set_epoch(0)
        first = [dataset[index][0].clone() for index in range(len(dataset))]
        dataset.set_epoch(0)
        second = [dataset[index][0] for index in range(len(dataset))]
        self.assertTrue(all(torch.equal(a, b) for a, b in zip(first, second, strict=True)))

    def test_validation_uses_bounded_deterministic_views(self):
        from training_tools.data import GroupCropDataset, Preprocessing
        report = self.gate()
        dataset = GroupCropDataset(self.root, report['rows_validation'], report['assets'],
            Preprocessing(input_size=64), training=False, max_views=1)
        self.addCleanup(dataset.close)
        self.assertEqual(len(dataset), 4)
        first = [(dataset[i][0].clone(), dataset[i][2]) for i in range(len(dataset))]
        second = [(dataset[i][0], dataset[i][2]) for i in range(len(dataset))]
        self.assertTrue(all(torch.equal(a[0], b[0]) and a[1] == b[1]
                            for a, b in zip(first, second, strict=True)))

    def test_test_split_is_never_decoded_by_training_or_validation(self):
        from training_tools.data import GroupCropDataset, Preprocessing
        report = self.gate()
        self.assertTrue(report['valid'], report)
        test_paths = {str((self.root / asset['relative_path']).resolve()).casefold()
                      for asset in self.fx.p1.assets if int(asset['media_asset_id'].split('-')[-1]) > 8}
        original = cv2.VideoCapture
        opened = []
        def capture(path, *args, **kwargs):
            actual = str(Path(path).resolve()).casefold()
            self.assertNotIn(actual, test_paths, 'Final test source was decoded during training')
            opened.append(actual)
            return original(path, *args, **kwargs)
        with patch('cv2.VideoCapture', side_effect=capture):
            for rows, training in ((report['rows_train'], True), (report['rows_validation'], False)):
                dataset = GroupCropDataset(self.root, rows, report['assets'],
                    Preprocessing(input_size=64), training=training)
                try:
                    for index in range(len(dataset)):
                        dataset[index]
                finally:
                    dataset.close()
        self.assertTrue(opened)

    def test_cached_and_uncached_preprocessing_yield_identical_tensors(self):
        from training_tools.data import GroupCropDataset, Preprocessing
        report = self.gate()
        results = []
        for capacity in (0, 1024 * 1024):
            dataset = GroupCropDataset(self.root, report['rows_validation'], report['assets'],
                Preprocessing(input_size=64, frame_cache_bytes=capacity), training=False)
            try:
                results.append([dataset[i] for i in range(len(dataset))])
            finally:
                dataset.close()
        self.assertEqual(len(results[0]), len(results[1]))
        for first, second in zip(*results, strict=True):
            self.assertTrue(torch.equal(first[0], second[0]))
            self.assertEqual(first[1:], second[1:])

    def test_constructor_rejects_final_test_rows_and_conflicting_group_classes(self):
        from training_tools.data import GroupCropDataset, Preprocessing
        report = self.gate()
        rows = copy.deepcopy(report['rows_train'])
        rows[0]['split'] = 'test'
        with self.assertRaises((ValueError, TypeError)):
            GroupCropDataset(self.root, rows, report['assets'], Preprocessing(input_size=64), training=True)
        rows = copy.deepcopy(report['rows_train'])
        rows[1]['study_class'] = 'HV'
        with self.assertRaises((ValueError, TypeError)):
            GroupCropDataset(self.root, rows, report['assets'], Preprocessing(input_size=64), training=True)

    def test_frame_cache_is_bounded_and_returned_tensors_do_not_alias_it(self):
        from training_tools.data import GroupCropDataset, Preprocessing
        report = self.gate()
        one_frame_bytes = 96 * 64 * 3
        dataset = GroupCropDataset(self.root, report['rows_validation'], report['assets'],
            Preprocessing(input_size=64, frame_cache_bytes=one_frame_bytes), training=False)
        try:
            expected = dataset[0][0].clone()
            changed = dataset[0][0]
            changed.zero_()
            self.assertTrue(torch.equal(dataset[0][0], expected))
            self.assertGreater(dataset.stats['cache_hits'], 0)
            for index in range(len(dataset)):
                dataset[index]
            self.assertLessEqual(dataset.stats['cache_bytes'], one_frame_bytes)
            self.assertLessEqual(dataset.stats['peak_cache_bytes'], one_frame_bytes)
            decodes = dataset.stats['decodes']
            dataset[0]
            self.assertGreater(dataset.stats['decodes'], decodes, 'An evicted frame must be decoded again')
        finally:
            dataset.close()
        self.assertEqual(dataset.stats['cache_bytes'], 0)

    def test_changed_source_is_rejected_even_when_frame_is_cached(self):
        from training_tools.data import GroupCropDataset, Preprocessing
        report = self.gate()
        dataset = GroupCropDataset(self.root, report['rows_validation'], report['assets'],
            Preprocessing(input_size=64), training=False)
        self.addCleanup(dataset.close)
        dataset[0]
        row = dataset.rows[0]
        path = self.root / report['assets'][row['media_asset_id']]['relative_path']
        with path.open('ab') as output:
            output.write(b'SYNTHETIC MUTATION')
        with self.assertRaises(ValueError):
            dataset[0]

    def test_activity_guard_aborts_before_any_frame_decode(self):
        from training_tools.data import GroupCropDataset, Preprocessing
        report = self.gate()
        def busy():
            raise ValueError('SYNTHETIC: live camera started')
        dataset = GroupCropDataset(self.root, report['rows_train'], report['assets'],
            Preprocessing(input_size=64), training=True, activity_guard=busy)
        self.addCleanup(dataset.close)
        with self.assertRaisesRegex(ValueError, 'live camera started'):
            dataset[0]
        self.assertEqual(dataset.stats['decodes'], 0)


if __name__ == '__main__':
    unittest.main()
