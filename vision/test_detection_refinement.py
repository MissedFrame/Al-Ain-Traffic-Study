from __future__ import annotations

from dataclasses import dataclass
import unittest

import numpy as np
from OTVision.domain.detection import Detection
from OTVision.domain.frame import DetectedFrame

from detection_refinement import (
    AccuracyProfileDetector,
    RefinementConfig,
    get_profile_settings,
    merge_cross_pass_detections,
    tile_windows,
)


T0 = object()


def det(label: str, xyxy: tuple[float, float, float, float], confidence: float = .9) -> Detection:
    x1, y1, x2, y2 = xyxy
    return Detection(label, confidence, x1, y1, x2 - x1, y2 - y1)


class RefinementTests(unittest.TestCase):
    def test_default_profile_is_bounded_to_full_plus_four_overlapping_tiles(self):
        windows = tile_windows(1280, 720)
        self.assertEqual(len(windows), 4)
        self.assertEqual(windows[0], (0, 0, 704, 396))
        self.assertEqual(windows[-1], (576, 324, 1280, 720))
        self.assertTrue(all(0 <= x1 < x2 <= 1280 and 0 <= y1 < y2 <= 720
                            for x1, y1, x2, y2 in windows))
        settings = get_profile_settings()
        self.assertEqual(settings["max_passes_per_frame"], 5)
        self.assertEqual(settings["input_size"], 640)
        self.assertEqual(settings["tile_fraction_per_axis"], .55)
        self.assertAlmostEqual(settings["overlap_fraction_within_tile"], 2 / 11, places=5)

    def test_small_or_invalid_frame_configuration_does_not_tile(self):
        self.assertEqual(tile_windows(1280, 240), [])
        with self.assertRaises(ValueError):
            RefinementConfig(tile_fraction=.49)

    def test_same_frame_pass_does_not_suppress_two_different_vehicle_objects(self):
        first_pass = [
            det("car", (100, 100, 180, 200)),
            det("truck", (155, 100, 235, 200)),
        ]
        second_pass = [
            det("car", (100, 100, 180, 200), .92),
            det("truck", (155, 100, 235, 200), .91),
        ]
        merged = merge_cross_pass_detections([first_pass, second_pass])
        self.assertEqual(len(merged), 2)
        self.assertEqual({item.label for item in merged}, {"car", "truck"})
        self.assertEqual({item.conf for item in merged}, {.9})

    def test_high_iou_cross_vehicle_class_duplicate_preserves_full_frame_label(self):
        car = det("car", (100, 100, 220, 260), .88)
        truck = det("truck", (101, 101, 221, 261), .94)
        merged = merge_cross_pass_detections([[car], [truck]])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].label, "car")
        self.assertEqual(merged[0].conf, .88)

    def test_higher_confidence_crop_duplicate_does_not_replace_full_frame_box(self):
        full = det("car", (100, 100, 220, 260), .61)
        crop = det("car", (102, 101, 222, 261), .96)
        merged = merge_cross_pass_detections([[full], [crop]])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0], full)

    def test_vehicle_area_ratio_gate_prevents_cross_class_merge(self):
        car = det("car", (100, 100, 220, 260), .88)
        truck = det("truck", (100, 100, 220, 400), .94)
        merged = merge_cross_pass_detections([[car], [truck]])
        self.assertEqual(len(merged), 2)

    def test_person_and_bicycle_are_never_cross_suppressed(self):
        person = det("person", (100, 100, 200, 300))
        bicycle = det("bicycle", (100, 100, 200, 300), .95)
        merged = merge_cross_pass_detections([[person], [bicycle]])
        self.assertEqual(len(merged), 2)
        self.assertEqual({item.label for item in merged}, {"person", "bicycle"})

    def test_nearby_overlapping_vehicle_boxes_below_strict_threshold_stay_separate(self):
        first = det("car", (100, 100, 200, 220))
        adjacent = det("car", (145, 100, 245, 220))
        repeated_first = det("car", (100, 100, 200, 220), .91)
        repeated_adjacent = det("car", (145, 100, 245, 220), .92)
        merged = merge_cross_pass_detections([[first, adjacent], [repeated_first, repeated_adjacent]])
        self.assertEqual(len(merged), 2)
        self.assertEqual({round(item.x, 1) for item in merged}, {100, 145})

    def test_wrapper_maps_tile_boxes_to_source_pixels_and_removes_cross_pass_duplicates(self):
        image = np.zeros((1000, 1000, 3), dtype=np.uint8)
        source_box = (475, 475, 525, 525)
        windows = tile_windows(1000, 1000)
        local_boxes = [
            source_box,
            (475, 475, 525, 525),
            (25, 475, 75, 525),
            (475, 25, 525, 75),
            (25, 25, 75, 75),
        ]
        self.assertEqual(len(windows), 4)

        class FakeDetector:
            config = type("Config", (), {"normalized": False})()

            def __init__(self):
                self.calls = 0

            def _predict(self, frame):
                local = local_boxes[self.calls]
                self.calls += 1
                detection = det("car", local)
                return DetectedFrame(
                    no=frame["frame"], occurrence=frame["occurrence"], source=frame["source"],
                    output=frame["output"], detections=[detection], image=None,
                )

        fake = FakeDetector()
        wrapper = AccuracyProfileDetector(fake)
        frame = {"data": image, "frame": 7, "source": "synthetic", "output": "", "occurrence": T0}
        result = wrapper._predict(frame)
        self.assertEqual(fake.calls, 5)
        self.assertEqual((result.no, result.source, result.occurrence), (7, "synthetic", T0))
        self.assertEqual(len(result.detections), 1)
        box = result.detections[0]
        self.assertEqual((box.x, box.y, box.x + box.w, box.y + box.h), source_box)

    def test_normalized_coordinates_remap_and_clipping_drop_degenerate_box(self):
        mapped = AccuracyProfileDetector._map_detections(
            [Detection("car", .9, .2, .25, .5, .5), Detection("car", .8, 2, 2, .1, .1)],
            200, 100, 50, 20, 300, 200, True,
        )
        self.assertEqual(len(mapped), 1)
        self.assertEqual((mapped[0].x, mapped[0].y, mapped[0].w, mapped[0].h), (90, 45, 100, 50))

    def test_detector_attributes_are_delegated(self):
        class FakeDetector:
            model_name = "existing-model"

        wrapper = AccuracyProfileDetector(FakeDetector())
        self.assertEqual(wrapper.model_name, "existing-model")
        self.assertEqual(wrapper.get_profile_settings()["profile"], "accuracy_tiled_v1")


if __name__ == "__main__":
    unittest.main()
