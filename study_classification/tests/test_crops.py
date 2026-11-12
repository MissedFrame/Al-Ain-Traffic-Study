import unittest

import cv2
import numpy as np

from study_classification.crops import CropConfig, owned_crop_bgr, preprocess_crop_bgr


class CropTests(unittest.TestCase):
    def config(self, **kwargs):
        return CropConfig(min_dimension=1, min_area=1, min_laplacian_variance=0,
                          reject_boundary=False, input_size=64, **kwargs)

    def test_owned_copy_survives_source_reuse_and_has_no_parent(self):
        frame = np.full((50, 60, 3), 42, np.uint8)
        crop, quality = owned_crop_bgr(frame, [10, 10, 30, 30], self.config())
        frame[:] = 0
        self.assertTrue(quality.accepted)
        self.assertIsNone(crop.base)
        self.assertTrue(crop.flags.owndata)
        self.assertFalse(crop.flags.writeable)
        self.assertTrue(np.all(crop == 42))

    def test_original_box_margin_rounding_clips_and_no_second_margin(self):
        frame = np.arange(20*100*3, dtype=np.uint8).reshape(20, 100, 3)
        config = self.config(margin=.1)
        crop, quality = owned_crop_bgr(frame, [0, 0, 100, 20], config)
        self.assertEqual(quality.crop_box, (0, 0, 100, 20))
        np.testing.assert_array_equal(crop, frame)
        actual = preprocess_crop_bgr(crop, config)
        canvas = np.full((64, 64, 3), 114, np.uint8)
        canvas[25:38] = cv2.resize(frame, (64, 13), interpolation=cv2.INTER_LINEAR)
        expected = np.ascontiguousarray(canvas[:, :, ::-1].transpose(2, 0, 1), dtype=np.float32)/255
        np.testing.assert_array_equal(actual, expected)

    def test_rgb_fp32_geometry_keeps_wide_vehicle_ends(self):
        frame = np.zeros((20, 100, 3), np.uint8)
        frame[:, :10] = (0, 0, 255)
        frame[:, -10:] = (255, 0, 0)
        crop, _ = owned_crop_bgr(frame, [0, 0, 100, 20], self.config(margin=0))
        result = preprocess_crop_bgr(crop, self.config(margin=0))
        self.assertEqual(result.dtype, np.float32)
        self.assertEqual(result.shape, (3, 64, 64))
        self.assertTrue(result.flags.c_contiguous)
        self.assertGreater(result[0, 32, 2], .9)
        self.assertGreater(result[2, 32, 61], .9)
        np.testing.assert_allclose(result[:, 0, 32], 114/255)

    def test_quality_rejects_boundary_size_and_blur_without_crop(self):
        frame = np.zeros((100, 100, 3), np.uint8)
        for box, reason in (([0, 0, 50, 50], 'boundary_touching'),
                            ([1, 1, 10, 10], 'crop_too_small'),
                            ([10, 10, 90, 90], 'blur_provisional')):
            crop, quality = owned_crop_bgr(frame, box)
            self.assertIsNone(crop)
            self.assertEqual(quality.reason, reason)

    def test_budget_reject_before_copy_and_no_source_changes(self):
        frame = np.zeros((100, 100, 3), np.uint8)
        crop, quality = owned_crop_bgr(frame, [0, 0, 100, 100], self.config(), max_bytes=29999)
        self.assertIsNone(crop)
        self.assertEqual(quality.reason, 'crop_byte_budget')
        self.assertEqual(int(frame.sum()), 0)

    def test_invalid_frames_boxes_and_configs(self):
        frame = np.zeros((20, 20, 3), np.uint8)
        for box in ([-1, 0, 10, 10], [0, 0, 30, 10], [0, 0, 0, 2],
                    [0, 0, float('nan'), 10], [False, 0, 10, 10], None):
            with self.subTest(box=box), self.assertRaises(ValueError):
                owned_crop_bgr(frame, box, self.config())
        for kwargs in ({'input_size': 63}, {'margin': -.1}, {'min_area': 0},
                       {'min_laplacian_variance': float('nan')}, {'reject_boundary': 1}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                CropConfig(**kwargs)


if __name__ == '__main__':
    unittest.main()
