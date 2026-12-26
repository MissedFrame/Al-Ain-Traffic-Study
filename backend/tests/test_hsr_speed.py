"""Automatic speed survey return with synthetic observations and independent coverage."""

from contextlib import redirect_stdout
import csv
from datetime import datetime, timedelta
from io import StringIO
import json
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch

from openpyxl import load_workbook

from traffic_api.hsr_speed import COVERAGE, OBSERVATIONS, speed_report

FRIDAY = datetime.fromisoformat("2027-01-15T00:00:00+04:00")
SCRIPT = Path(__file__).resolve().parents[2] / "scripts/hsr-speed.py"


def coverage(at, count=0, direction="N"):
    return ["L1", 24.35, 54.42, direction, at.isoformat(), "complete", count, "", "CAL-TEST"]


def sample(at, code, speed, direction="N"):
    return ["L1", direction, code, at.isoformat(), speed]


def values(book, name):
    rows = iter(book[name].values)
    head = next(rows)
    return [dict(zip(head, r, strict=True)) for r in rows]


class SpeedSurveyTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.obs, self.cov, self.out = root / "observations.csv", root / "coverage.csv", root / "speed.xlsx"

    def files(self, evidence, observations):
        for path, header, rows in ((self.obs, OBSERVATIONS, observations), (self.cov, COVERAGE, evidence)):
            with path.open("w", newline="", encoding="utf-8-sig") as f:
                writer = csv.writer(f)
                writer.writerow(header)
                writer.writerows(rows)

    def load(self):
        book = load_workbook(self.out)
        self.addCleanup(book.close)
        self.assertTrue(all(c.data_type != "f" for sheet in book for row in sheet for c in row))
        return book

    def test_cli_bins_direction_zero_and_interpolation(self):
        evidence, observations = [], []
        for direction in ("N", "S"):
            speeds = (0, 9.999, 10, 19.9, 20, 60) if direction == "N" else (92,)
            for i in range(96):
                at = FRIDAY + timedelta(minutes=i * 15)
                evidence.append(coverage(at, len(speeds) if not i else 0, direction))
            for i, speed in enumerate(speeds):
                observations.append(sample(FRIDAY + timedelta(seconds=i), str(i), speed, direction))
        self.files(evidence, observations)
        output = StringIO()
        argv = [str(SCRIPT), "--observations", str(self.obs), "--coverage", str(self.cov), "--output", str(self.out)]
        with patch.object(sys, "argv", argv), redirect_stdout(output):
            runpy.run_path(str(SCRIPT), run_name="__main__")
        metadata = json.loads(output.getvalue())
        self.assertEqual(metadata["status"], "draft")
        self.assertFalse(metadata["certified"])
        self.assertEqual((metadata["incomplete_quarters"], metadata["observations"]), (0, 7))
        book = self.load()
        hours = values(book, "Hourly")
        self.assertEqual(len(hours), 48)
        north, empty, south = hours[0], hours[1], hours[24]
        self.assertEqual([north[k] for k in ("0-<10_kmh", "10-<20_kmh", "20-<30_kmh", "60-<70_kmh")],
                         [2, 2, 1, 1])
        self.assertEqual(north["p85_kmh"], 30)
        self.assertAlmostEqual(north["mean_kmh"], 119.899 / 6, places=5)
        self.assertEqual((south["p85_kmh"], south["90-<100_kmh"]), (92, 1))
        self.assertEqual((empty["coverage"], empty["samples"], empty["0-<10_kmh"]), ("complete", 0, 0))
        self.assertIsNone(empty["mean_kmh"])
        self.assertIsNone(empty["p85_kmh"])
        self.assertEqual(len(values(book, "Raw speeds")), 7)
        self.assertEqual(len(values(book, "Coverage")), 192)
        self.assertEqual(len(book["Speed charts"]._charts), 2)
        self.assertEqual(book["Speed charts"]._charts[0].series[1].val.numRef.f, "'Speed charts'!$H$2:$H$25")
        self.assertIn("$I$49", book["Speed charts"].print_area)
        self.assertFalse(book["Speed charts"]._charts[0].legend.overlay)

    def test_calendar_windows_are_vehicle_weighted_and_preserve_direction(self):
        evidence, observations = [], []
        for day in range(3):
            for i in range(96):
                at = FRIDAY + timedelta(days=day, minutes=i * 15)
                speeds = {0: [80], 24: [20] * (1 + day), 72: [40], 88: [60]}.get(i, [])
                evidence.append(coverage(at, len(speeds)))
                observations.extend(sample(at, f"{day}-{i}-{n}", speed) for n, speed in enumerate(speeds))
        self.files(evidence, observations)
        speed_report(self.obs, self.cov, self.out)
        book = self.load()
        days = values(book, "Daily")
        self.assertEqual(len(days), 9)
        self.assertEqual([d["samples"] for d in days[:3]], [1, 2, 4])
        self.assertEqual([d["mean_kmh"] for d in days[:3]], [20, 30, 50])
        groups = values(book, "Weekday weekend")
        self.assertEqual([r["days"] for r in groups], [1, 1, 1, 2, 2, 2])
        self.assertEqual([r["samples"] for r in groups], [1, 2, 4, 5, 7, 11])
        self.assertAlmostEqual(groups[4]["mean_kmh"], 180 / 7, places=5)
        self.assertEqual(groups[5]["p85_kmh"], 70)

    def test_outage_mismatch_and_missing_evidence_withhold_only_affected_summaries(self):
        evidence = [coverage(FRIDAY + timedelta(minutes=i * 15)) for i in range(96)]
        evidence[0][5:9] = ["outage", None, "Power loss", None]
        evidence[88][6] = 2
        del evidence[74]
        observations = [
            sample(FRIDAY, "out", 90),
            sample(FRIDAY + timedelta(hours=18, minutes=30), "missing", 80),
            sample(FRIDAY + timedelta(hours=22), "short", 70),
        ]
        self.files(evidence, observations)
        report = speed_report(self.obs, self.cov, self.out)
        self.assertEqual((report["incomplete_quarters"], report["excluded_observations"]), (3, 3))
        book = self.load()
        excluded = [r["excluded_reason"] for r in values(book, "Raw speeds")]
        self.assertEqual(excluded, ["Power loss", "No coverage record", "Observation count differs from coverage record"])
        register = values(book, "Coverage")
        self.assertEqual((register[88]["declared_coverage"], register[88]["coverage"]), ("complete", "partial"))
        self.assertEqual((register[74]["declared_coverage"], register[74]["coverage"]), (None, "missing"))
        self.assertEqual([r["samples"] for r in values(book, "Daily")], [0, None, None])
        self.assertEqual([r["samples"] for r in values(book, "Weekday weekend")], [0, None, None])
        hours = values(book, "Hourly")
        for i in (0, 18, 22):
            self.assertEqual(hours[i]["coverage"], "partial")
            self.assertIsNone(hours[i]["mean_kmh"])
            self.assertIsNone(hours[i]["0-<10_kmh"])
        self.assertEqual(hours[1]["samples"], 0)

    def test_new_file_only_and_day_gaps_are_explicit(self):
        self.files([coverage(FRIDAY), coverage(FRIDAY + timedelta(days=2))], [])
        report = speed_report(self.obs, self.cov, self.out)
        self.assertEqual((report["days"], report["incomplete_quarters"]), (3, 286))
        original = self.out.read_bytes()
        with self.assertRaises(FileExistsError):
            speed_report(self.obs, self.cov, self.out)
        self.assertEqual(self.out.read_bytes(), original)

    def test_invalid_coverage_and_observations_are_rejected(self):
        def changed(row, pos, value):
            row[pos] = value
            return row

        canonical = coverage(FRIDAY)
        event = sample(FRIDAY, "id", 10)
        cases = [
            ([], []),
            ([canonical, canonical], []),
            ([canonical, changed(coverage(FRIDAY + timedelta(minutes=15)), 1, 33)], []),
            ([coverage(FRIDAY + timedelta(minutes=7))], []),
            ([changed(coverage(FRIDAY), 1, "NaN")], []),
            ([changed(coverage(FRIDAY), 5, "outage")], []),
            ([changed(coverage(FRIDAY), 6, "")], []),
            ([changed(coverage(FRIDAY), 8, "")], []),
            ([changed(coverage(FRIDAY), 8, "=FORMULA")], []),
            ([canonical], [event, event]),
            ([canonical], [sample(FRIDAY, "id", -1)]),
            ([canonical], [sample(FRIDAY, "id", float("inf"))]),
            ([canonical], [sample(FRIDAY, "id", 20, "west")]),
            ([canonical], [sample(FRIDAY + timedelta(days=1), "id", 20)]),
            ([canonical], [changed(event.copy(), 3, "2027-01-15T00:00:00Z")]),
        ]
        for evidence, observations in cases:
            with self.subTest(evidence=evidence, observations=observations):
                self.files(evidence, observations)
                with self.assertRaises(ValueError):
                    speed_report(self.obs, self.cov, self.out)
                self.assertFalse(self.out.exists())
