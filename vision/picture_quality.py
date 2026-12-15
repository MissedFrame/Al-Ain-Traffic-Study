"""Advisory picture checks on unannotated live images. Never retain a frame."""
import cv2
import numpy as np


class PictureProbe:
    """Compare tiny luminance samples. The host debounces in source time."""

    def __init__(self):
        self.previous = None

    def sample(self, image):
        thumb = cv2.resize(image, (96, 54), interpolation=cv2.INTER_AREA)
        gray = cv2.cvtColor(thumb, cv2.COLOR_BGR2GRAY)
        previous, self.previous = self.previous, gray
        low, high = cv2.minMaxLoc(gray)[:2]
        if high <= 12:
            return 'blackout'
        if low >= 243:
            return 'whiteout'
        # Look for a solid interior band spanning the view. Ignore edge
        # letterboxing. This is a heuristic, not a calibrated visibility test.
        for axis in (gray[4:-4], gray.T[7:-7]):
            solid = np.ptp(axis, axis=1) <= 4
            if np.any(solid[:-3] & solid[1:-2] & solid[2:-1] & solid[3:]):
                return 'obstructed'
        if previous is not None and np.array_equal(previous, gray):
            return 'frozen'
        return 'ok'
