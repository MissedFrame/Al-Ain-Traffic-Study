"""Geometry warnings never depend on human labels or model decisions."""

import unittest

from study_classification.itc_integrity import FLAGS, integrity_flags
from vision.field_geometry import FrameGeometry


class TrackIntegrityTests(unittest.TestCase):
    def result(self, last, elapsed=500_000):
        geo = FrameGeometry(1)
        geo.append(0, [(1, (.1, .1, .2, .2)), (2, (.4, .4, .5, .5))])
        geo.append(elapsed, [(1, last)])
        return dict(frames=2, tracks_detail=[dict(track_id=1), dict(track_id=2)], **geo.export())

    def test_independent_and_combined_reasons(self):
        self.assertEqual(integrity_flags(self.result((.2, .1, .4, .2))), {1: [], 2: []})
        self.assertEqual(integrity_flags(self.result((.1, .1, .2, .2), 500_001))[1], ["observation_gap"])
        self.assertEqual(integrity_flags(self.result((.1, .3, .2, .4)))[1], ["position_jump"])
        self.assertEqual(integrity_flags(self.result((.1, .1, .301, .2)))[1], ["scale_jump"])
        self.assertEqual(integrity_flags(self.result((.7, .6, .92, .9), 900_000))[1], list(FLAGS))

    def test_missing_geometry_or_inconsistent_keys_are_not_a_clean_result(self):
        result = self.result((.1, .1, .2, .2))
        for update in (dict(frame_geometry=None), dict(frames=3), dict(tracks_detail=[dict(track_id=1)]),
                       dict(tracks_detail=[dict(track_id=i) for i in (1, 2, 3)]),
                       dict(tracks_detail=[dict(track_id=i) for i in (1, 1)])):
            with self.assertRaises(ValueError):
                integrity_flags(result | update)
