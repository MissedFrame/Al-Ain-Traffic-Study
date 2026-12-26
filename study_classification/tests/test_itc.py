"""A native family label cannot prove axle count or legal gross weight."""

import unittest

from study_classification.itc import detail, validate_detail, validate_evidence


class DetailedFieldClassification(unittest.TestCase):
    def test_supported_types_remain_separate(self):
        for coarse, label, vehicle in (
            ("LV", "Hatchback", "CAR"), ("LV", "Sedan", "CAR"), ("LV", "SUV", "CAR"),
            ("HV", "Bus", "BUS"), ("MC", "Two Wheeler", "MC"),
            ("HV", "Truck", "UNKNOWN"), ("MV", "Minibus", "UNKNOWN"), ("MV", "Van", "UNKNOWN"),
            ("MV", "LCV", "UNKNOWN"), ("MV", "Tempo Traveller", "UNKNOWN"),
            ("UNKNOWN", "Pickup", "UNKNOWN"), ("UNKNOWN", "Bus", "UNKNOWN"),
        ):
            with self.subTest(label=label, coarse=coarse):
                result = detail(coarse, 3, {label: 3})
                self.assertEqual((result["native_label"], result["itc_auto"]), (label, vehicle))
                self.assertEqual(validate_detail(result, coarse, 3), result)

    def test_coarse_consensus_is_not_detailed_consensus(self):
        result = detail("HV", 5, {"Bus": 4, "Truck": 1})
        self.assertEqual((result["itc_auto"], result["itc_reason"]), ("UNKNOWN", "conflicting_native_classes"))
        self.assertEqual(detail("HV", 3, {})["itc_auto"], "UNKNOWN")
        self.assertEqual(detail("MC", 3, {})["itc_auto"], "MC")
        self.assertEqual(detail("LV", 4, {"Hatchback": 2, "Sedan": 2})["itc_auto"], "CAR")
        self.assertEqual(detail("LV", 2, {"SUV": 2})["itc_auto"], "UNKNOWN")
        self.assertEqual(detail("LV", 3, {"SUV": 2})["itc_auto"], "UNKNOWN")
        for change in ({"native_label": "Truck"}, {"itc_auto": "BUS"}, {"native_votes": '{"Bus":5}'},
                       {"native_votes": '{"Bus":true}'}, {"native_votes": '{"Bus":3,"Bus":1}'}):
            with self.assertRaises(ValueError):
                validate_detail(result | change, "HV", 5)

    def test_evidence_reference_is_required_for_weight_and_other(self):
        for label in ("VAN", "OTHER"):
            for bad in ("", None, "   ", "rtsp://password", "name@example.com", "=value", "A" * 161):
                with self.assertRaises(ValueError):
                    validate_evidence(label, bad)
            self.assertEqual(validate_evidence(label, "  Schedule 4  "), "Schedule 4")
        self.assertIsNone(validate_evidence("RIGID3", None))
        with self.assertRaises(ValueError):
            validate_evidence("VAN-ANY", None)
