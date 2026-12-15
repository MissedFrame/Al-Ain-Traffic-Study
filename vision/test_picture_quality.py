"""No camera or image files required."""
import unittest
import numpy as np

from vision.picture_quality import PictureProbe


class PictureProbeTests(unittest.TestCase):
    def setUp(self):
        self.probe = PictureProbe()
        self.scene = np.random.default_rng(13).integers(0, 256, (360, 640, 3), dtype=np.uint8)

    def test_luminance_extremes(self):
        for value, expected in ((0, 'blackout'), (12, 'blackout'), (243, 'whiteout'), (255, 'whiteout')):
            with self.subTest(value=value):
                self.assertEqual(self.probe.sample(np.full_like(self.scene, value)), expected)

    def test_repeated_scene_then_motion(self):
        self.assertEqual(self.probe.sample(self.scene), 'ok')
        self.assertEqual(self.probe.sample(self.scene.copy()), 'frozen')
        self.scene[120:180, 125:190] = 255
        self.assertEqual(self.probe.sample(self.scene), 'ok')
        self.assertEqual(self.probe.previous.nbytes, 96 * 54)

    def test_bands_and_letterboxing(self):
        for axis in (0, 1):
            blocked = self.scene.copy()
            blocked.swapaxes(0, axis)[200:260] = 0
            self.assertEqual(self.probe.sample(blocked), 'obstructed')
        self.scene[:20] = self.scene[-20:] = 0
        self.assertEqual(self.probe.sample(self.scene), 'ok')
