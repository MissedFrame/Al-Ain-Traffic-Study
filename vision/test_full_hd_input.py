"""The 1080p shortcut must preserve the exact model input, with no shared buffer."""
import unittest

import cv2
import numpy as np
from vision.openvino_runtime import full_hd_input, rgb_input
from vision.field_overhead import prepare


class FullHDTests(unittest.TestCase):
    def test_every_byte_and_contiguous_ownership(self):
        image = np.arange(1080 * 1920 * 3, dtype=np.uint8).reshape(1080, 1920, 3)
        other = np.random.default_rng(42).integers(0, 256, image.shape, dtype=np.uint8)
        for frame in [image, other, other[:, ::-1]]:
            resized = cv2.resize(frame, (640, 360), interpolation=cv2.INTER_LINEAR)
            reference = rgb_input(cv2.copyMakeBorder(
                resized, 140, 140, 0, 0, cv2.BORDER_CONSTANT, value=(114, 114, 114)))
            actual = full_hd_input(frame)
            overhead, geometry = prepare(frame)
            self.assertEqual(geometry, (1920, 1080, 640, 360, 0, 140))
            self.assertEqual(actual.dtype, np.float32)
            self.assertTrue(actual.flags.c_contiguous and actual.flags.owndata)
            self.assertFalse(np.shares_memory(actual, overhead))
            np.testing.assert_array_equal(actual, reference)
            np.testing.assert_array_equal(overhead, reference)

    def test_only_full_hd_bgr8(self):
        for image in (np.zeros((1080, 1920, 3), dtype=np.float32),
                      np.zeros((1080, 1920), dtype=np.uint8),
                      np.zeros((720, 1280, 3), dtype=np.uint8)):
            with self.assertRaises(ValueError):
                full_hd_input(image)
        _, geometry = prepare(np.zeros((720, 1280, 3), dtype=np.uint8))
        self.assertEqual(geometry, (1280, 720, 640, 360, 0, 140))
