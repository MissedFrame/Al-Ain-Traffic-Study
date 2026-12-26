import copy
import unittest
from unittest.mock import patch
from study_classification import field_passage_review as review


def match(raw):
    return dict(raw=raw, confidence=0.9, overlap=0.76)


def views(body, uvh, local):
    return [
        dict(
            frame=f,
            us=f * 200_000,
            early=False,
            edge=False,
            width=44,
            height=59,
            cover=0.12,
            body=body,
            margin=0.7,
            score=0.92,
            uvh=match(uvh),
            local=match(local),
            roof=match("car"),
            wide=match("car"),
        )
        for f in range(1, 7)
    ]


def check(label, rows, overhead=False, stable=True):
    return review.decide(dict(label=label, label_consistent=stable), rows, 600_000, overhead)[0]


class PassageReviewTests(unittest.TestCase):
    def test_distant_cars_require_both_detectors_and_no_competing_body(self):
        rows = views("other", "Sedan", "car")
        for row in rows:
            row["uvh"]["confidence"] = 0.62
        self.assertEqual(check("car", rows), "LV")
        self.assertIsNone(check("car", rows, stable=False))
        rows[1]["body"] = "van"
        self.assertIsNone(check("car", rows))
        rows[1]["body"] = "other"
        for row in rows[1:]:
            row["local"] = None
        self.assertIsNone(check("car", rows))

    def test_cropped_exit_needs_consistent_height_and_visible_crossing(self):
        rows = views("car", "Sedan", "car")
        for i, v in enumerate(rows):
            v.update(height=180, width=510 if i < 3 else 190, edge=i >= 3)
        self.assertEqual(review.decide(dict(label="car", label_consistent=True), rows, 600000, False),
                         ("LV", "edge_car_agreement"))
        rows[2]["edge"] = True
        self.assertIsNone(check("car", rows))
        rows[2]["edge"] = False
        rows[3]["height"] = 50
        self.assertIsNone(check("car", rows))

    def test_distinct_frames_and_near_line_required(self):
        data = views("car", "Sedan", "car")
        self.assertEqual(check("car", data), "LV")
        self.assertIsNone(check("car", data[:2]))
        with self.assertRaises(ValueError):
            check("car", [data[0]] * 5)
        for row in data:
            row["us"] += 940_000
        self.assertIsNone(check("car", data))

    def test_overhead_scales_are_one_observation(self):
        data = views("car", "Three-wheeler", "car")
        self.assertEqual(check("car", data, True), "LV")
        for v in data[3:]:
            v["roof"] = v["wide"] = None
        self.assertIsNone(check("car", data, True))
        for v in data[3:]:
            v["wide"] = match("car")
        self.assertEqual(check("car", data, True), "LV")
        data[1]["roof"] = match("van")
        self.assertIsNone(check("car", data, True))

    def test_van_and_lcv_votes_block_heavy(self):
        data = views("truck", "Truck", "bus")
        self.assertEqual(check("bus", data), "HV")
        data[0]["uvh"] = data[1]["uvh"] = match("LCV")
        self.assertIsNone(check("bus", data))
        self.assertIsNone(check("truck", views("van", "LCV", "truck")))

    def test_occluded_heavy_requires_continuous_support(self):
        data = views("truck", "Truck", "truck")
        for row in data[:4]:
            row["uvh"] = None
        self.assertEqual(check("bus", data, False, False), "HV")
        data[4]["uvh"] = None
        self.assertIsNone(check("bus", data, False, False))

    def test_muv_is_never_sufficient_alone(self):
        self.assertIsNone(check("truck", views("van", "MUV", "car")))
        self.assertIsNone(check("truck", views("car", "MUV", "truck")))
        self.assertEqual(check("truck", views("car", "MUV", "car")), "LV")

    def test_rider_shape_jump_and_rickshaw_veto(self):
        data = views("motorcycle", "Two-wheeler", "motorcycle")
        self.assertEqual(check("motorcycle", data), "MC")
        data[2]["width"] *= 3
        self.assertIsNone(check("motorcycle", data))
        data[2]["height"] *= 3
        data[3]["uvh"] = match("Three-wheeler")
        self.assertIsNone(check("motorcycle", data))

    def test_repeated_crossings_and_retained_labels(self):
        before = dict(
            policy=review.PREVIOUS,
            session="A",
            source="B",
            tracks=[dict(track=1, trial="UNKNOWN"), dict(track=2, trial="3W")],
        )
        original = dict(
            session_id="A",
            source_info=dict(sha256="B"),
            frames=50,
            profile={},
            tracks_detail=[
                dict(
                    track_id=i,
                    study_class="UNKNOWN",
                    first_frame=1,
                    last_frame=50,
                    label="car",
                    label_consistent=True,
                )
                for i in (1, 2)
            ],
            events=[
                dict(track_id=i, elapsed_us=us) for i, us in [(1, 600_000), (1, 5_600_000), (2, 600_000)]
            ],
        )
        before["events"] = [
            dict(e, trial=before["tracks"][e["track_id"] - 1]["trial"]) for e in original["events"]
        ]
        initial = copy.deepcopy(before)
        data = views("car", "Sedan", "car")
        meta = dict(overhead=False, controls=1, frames=50)
        with patch.object(review, "evidence", return_value=(meta, {1: data, 2: list(data)}, {})):
            result = review.apply_review(original, before, ".", "yolov8s")
            self.assertEqual([e["trial"] for e in result["events"]], ["UNKNOWN", "UNKNOWN", "3W"])
            data.extend([dict(v, us=v["us"] + 5_000_000, frame=v["frame"] + 25) for v in list(data)])
            result = review.apply_review(original, before, ".", "yolov8s")
            self.assertEqual([e["trial"] for e in result["events"]], ["LV", "LV", "3W"])
            self.assertEqual(result["trial_crossing_counts"]["LV"], 2)
            self.assertEqual(result["trial_counts"]["LV"], 1)
            self.assertEqual(initial, before)
            before["events"][1]["elapsed_us"] += 1
            with self.assertRaises(ValueError):
                review.apply_review(original, before, ".", "yolov8s")

    def test_model_and_session_mismatch(self):
        with self.assertRaises(ValueError):
            review._events(dict(source_info=dict(sha256="a")), dict(source="b"))
