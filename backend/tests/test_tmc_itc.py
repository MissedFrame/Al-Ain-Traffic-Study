"""Checks at the boundary between the retained HSR plan and a movement recount."""

from datetime import datetime
from types import SimpleNamespace
import unittest

from traffic_api.hsr_project import TmcPoint
from traffic_api.tmc_itc import _sample_ok, class_map
from study_classification.itc import DETAILED_CLASSES


class TmcReferenceTests(unittest.TestCase):
    def test_class_mapping_must_preserve_unknown_without_collapsing_other_classes(self):
        labels = {k: k for k in DETAILED_CLASSES}
        project = SimpleNamespace(
            mapping=SimpleNamespace(approval_reference="agreement", video_classes=labels),
            itc=SimpleNamespace(variation_reference=None),
        )
        self.assertEqual(class_map(project), labels)
        labels["VAN"] = "OTHER"
        self.assertFalse(class_map(project))
        project.itc.variation_reference = "agreed project regrouping"
        self.assertEqual(class_map(project), labels)
        labels["VAN"] = "Unknown"
        self.assertFalse(class_map(project))
        labels["VAN"] = "UNKNOWN "
        self.assertFalse(class_map(project))

    def test_explicit_zero_and_class_difference_in_sample(self):
        plan = {"routes": [dict(id="R001", turn="Right")]}
        row = SimpleNamespace(
            start_local=datetime.fromisoformat("2027-01-12T06:00:00+04:00"),
            counts={"LIGHT": 0, "BUS": 0},
            movement="R001 Right",
        )
        limits = SimpleNamespace(max_total_difference=0, max_class_difference=0)
        mapping = {"CAR": "LIGHT", "VAN": "LIGHT", "BUS": "BUS", "UNKNOWN": "UNKNOWN"}
        events = []

        def check():
            return _sample_ok([row], plan, events, mapping, limits)

        self.assertTrue(check())
        events.append(
            dict(
                decision="accept", route_id="R001", exit_time="2027-01-12T06:14:59+04:00", vehicle_class="VAN"
            )
        )
        self.assertFalse(check())
        row.counts["BUS"] = 1
        self.assertFalse(check())
        limits.max_class_difference = 1
        self.assertTrue(check())
        events[0]["vehicle_class"] = "UNKNOWN"
        self.assertFalse(check())
        row.movement = "Wrong route"
        self.assertFalse(check())

    def test_location_requires_non_placeholder_evidence(self):
        for key in ("crs", "confirmation"):
            args = dict(crs="survey grid", confirmation="location agreement", reference="TMC-1")
            for text in ("", "   ", "TBD", "unknown", "PENDING", "N/A"):
                args[key] = text
                with self.assertRaises(ValueError):
                    TmcPoint(**args)
