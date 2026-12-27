from datetime import date
from io import StringIO
from pathlib import Path
import runpy
import unittest

from traffic_api.field_store import CameraSpec
from traffic_api.hsr_project import ClockCheck, Project, capture_margins, clock_windows, template


SCRIPT = Path(__file__).resolve().parents[2] / "scripts/hsr-calibrate.py"
MODULE = runpy.run_path(str(SCRIPT))
calibrate = MODULE["calibrate"]
HEADER = ",".join(MODULE["FIELDS"]) + "\n"


def samples(camera, values):
    return "".join(
        f"{camera},m{i},2026-01-07T0{i}:00:00.{value:06d}Z,2026-01-07T0{i + 4}:00:00.100+04:00,15\n"
        for i, value in enumerate(values)
    )


class HsrCalibrationTests(unittest.TestCase):
    def test_measurement_covers_traversal_startup_and_tail(self):
        plan, config = template(date(2027, 1, 11))
        site, spec = plan.sites[0], config.cameras[0]
        plan.sites, config.cameras = [site], [spec]
        plan.calendar_confirmed = True
        spec.calibration_id = "gates"
        spec.sync_uncertainty_ms, spec.clock_offset_ms = 5, 0
        spec.sync_checked_at = "2027-01-12T05:57:30+04:00"
        config.shift_hours = 3.05
        self.assertEqual(capture_margins(spec), (150, 30))
        self.assertFalse(plan.problems(config))
        spec.movement["max_travel_seconds"] = 240
        self.assertEqual(capture_margins(spec), (270, 30))
        self.assertFalse(next(clock_windows(plan, site, spec)).valid)
        self.assertTrue(any("shift limit" in e for e in plan.problems(config)))
        spec.sync_checked_at = "2027-01-12T05:55:30+04:00"
        config.shift_hours = 4
        self.assertFalse(plan.problems(config))
        plan.sync_valid_hours = 4
        spec.sync_checked_at = "2027-01-12T05:00:00+04:00"
        self.assertFalse(next(clock_windows(plan, site, spec)).valid)

    def test_clock_history_rejects_ambiguous_checks_and_overlapping_raw_windows(self):
        plan, config = template(date(2027, 1, 11))
        spec = config.cameras[0]
        spec.sync_checked_at = "2027-01-12T05:00:00+04:00"
        spec.clock_offset_ms, spec.sync_uncertainty_ms = 0, 5
        sample = dict(camera_id="cam01", sync_checked_at="2027-01-12T10:00:00+04:00",
                      clock_offset_ms=10800000, sync_uncertainty_ms=5, reference="check-2")
        for change in (dict(sync_checked_at="2027-01-12T10:00:00"), dict(reference="  "),
                       dict(reference="=invalid"), dict(sync_uncertainty_ms=-1), dict(clock_offset_ms=True)):
            with self.assertRaises(ValueError):
                ClockCheck.model_validate({**sample, **change})
        plan.clock_checks = [ClockCheck(**sample)]
        with self.assertRaisesRegex(ValueError, "overlap"):
            list(clock_windows(plan, plan.sites[0], spec))
        plan.clock_checks *= 2
        with self.assertRaisesRegex(ValueError, "increasing"):
            Project.model_validate_json(plan.model_dump_json())

    def test_multiple_cameras_sign_rounding_and_outlier_uncertainty(self):
        a = samples("cam01", [180_200, 182_900, 181_000])
        b = samples("cam02", [60_000, 60_000, 75_001])
        report = calibrate(StringIO(HEADER + a + b))
        self.assertEqual(report, calibrate(StringIO(HEADER + b + a)))
        for key, offset, uncertainty in [("cam01", -81, 17), ("cam02", 40, 31)]:
            item = report["cameras"][key]
            settings = item["camera_settings"]
            CameraSpec(camera_id=key, name="Example", main="rtsp://127.0.0.1/test", **settings)
            self.assertEqual(settings["clock_offset_ms"], offset)
            self.assertEqual(settings["sync_uncertainty_ms"], uncertainty)
            self.assertEqual(settings["sync_checked_at"], "2026-01-07T02:00:00.100000+00:00")
            self.assertEqual(len(item["residuals"]), 3)
        self.assertEqual(report["cameras"]["cam02"]["residuals"][-1]["residual_us"], 15001)

    def test_documented_example_parses(self):
        csv = HEADER + MODULE["__doc__"].split(HEADER)[1].split("\n\n")[0]
        example = calibrate(StringIO(csv))["cameras"]["cam01"]["camera_settings"]
        self.assertEqual(calibrate(StringIO(csv.replace("cam01", "cam22")))["cameras"]["cam22"]["camera_settings"], example)
        self.assertEqual(example["clock_offset_ms"], -82)
        self.assertEqual(example["sync_uncertainty_ms"], 42)

    def test_bad_or_incomplete_sync_observations_are_rejected(self):
        a = samples("cam01", [100_000] * 3)
        b = samples("cam02", [100_000] * 3)
        for body in (
            "",
            a + a,
            a + b.replace("m1", "different"),
            a + b.replace(".100+04", ".111+04"),
            samples("cam01", [100_000] * 2),
            a.replace("cam01", "cam23"),
            a.replace(",15", ",-1"),
            a.replace("Z", ""),
            a.replace("Z", "+24:00"),
            a.replace("T01", "T00"),
            a.replace("T05", "T04"),
            a.replace("2026", "2050", 1),
        ):
            with self.subTest(body=body), self.assertRaises(ValueError):
                calibrate(StringIO(HEADER + body))
        with self.assertRaises(ValueError):
            calibrate(StringIO("camera_id\ncam01\n"))
