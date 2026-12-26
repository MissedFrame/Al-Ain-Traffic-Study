"""Route, approach, junction, peak and chart checks with disposable evidence."""

import csv
from datetime import date, datetime, timedelta
from io import BytesIO, StringIO
from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile

from openpyxl import load_workbook

from traffic_api.hsr_itc_reports import tables
from traffic_api.hsr_project import DUBAI, template
from traffic_api.hsr_survey import package


MONDAY = date(2027, 1, 11)
TUESDAY = datetime(2027, 1, 12, 6, tzinfo=DUBAI)
MAPPING = {
    "video_classes": {"saloon": "CAR", "taxi": "CAR", "bus": "BUS", "UNKNOWN": "UNKNOWN"},
    "tube_classes": {"A": "CAR", "B": "BUS"},
}


class ItcReportTests(unittest.TestCase):
    def setUp(self):
        self.plan, self.config = template(MONDAY)
        self.grid, self.records = {}, {}

    def row(self, at, movement, counts, route, *, site="F01-TMC-1", kind="TMC", state="complete"):
        key = kind, site, at.isoformat(), movement
        self.grid[key] = (*route, state)
        self.records[key] = dict(
            observed_total=sum(counts.values()) if state != "missing" else None,
            coverage=state, counts=counts,
        )
        return key

    def report(self):
        return {
            title: [dict(zip(head, row, strict=True)) for row in rows]
            for title, head, rows in tables(self.plan, self.grid, self.records, MAPPING)
        }

    def test_junction_peak_uses_one_time_for_all_approaches_and_movements(self):
        for i in range(12):
            at = TUESDAY + timedelta(minutes=15 * i)
            # North peaks at 06:15 and South at 08:00. Use the junction maximum.
            self.row(at, "R001 Left", {"CAR": 9 if 1 <= i < 5 else 0}, ("N", "E"))
            self.row(at, "R002 Through", {"UNKNOWN": 1}, ("N", "S"))
            self.row(at, "R003 Through", {"BUS": 3 if i >= 8 else 0}, ("S", "N"))
        book = self.report()
        self.assertEqual(len(book["Movement plan"]), 3)
        self.assertEqual(len(book["TMC approach 15"]), 24)
        self.assertEqual(len(book["TMC junction 15"]), 12)
        self.assertEqual(len(book["TMC movement hourly"]), 9)
        self.assertEqual(len(book["TMC approach hourly"]), 6)
        self.assertEqual(len(book["TMC junction hourly"]), 3)
        self.assertEqual([r["total"] for r in book["TMC junction hourly"]], [31, 13, 16])
        self.assertEqual([r["total"] for r in book["TMC junction 15"][:3]], [1, 10, 10])
        self.assertEqual([r["total"] for r in book["TMC approach 15"][:4]], [1, 0, 10, 0])
        am, midday, pm = book["TMC peaks"]
        self.assertEqual((am["period"], am["peak_start"], am["total"]), ("AM", "06:15", 40))
        self.assertEqual((am["class_CAR"], am["class_BUS"], am["class_UNKNOWN"]), (36, 0, 4))
        for missing in (midday, pm):
            self.assertEqual(missing["coverage"], "missing")
            self.assertIsNone(missing["peak_start"])
            self.assertIsNone(missing["total"])
        for name, expected in (("TMC peak approaches", [40, 0]), ("TMC peak movements", [36, 4, 0])):
            selected = [r for r in book[name] if r["period"] == "AM"]
            self.assertEqual({r["peak_start"] for r in selected}, {"06:15"})
            self.assertEqual([r["total"] for r in selected], expected)
            self.assertEqual(sum(r["total"] for r in selected), am["total"])

    def test_missing_or_partial_route_withholds_junction_peak_but_keeps_separate_approach(self):
        for i in range(12):
            at = TUESDAY + timedelta(minutes=15 * i)
            self.row(at, "R001 Through", {"CAR": 10}, ("N", "S"))
            if i == 6:
                continue
            state = "partial" if i == 11 else "complete"
            self.row(at, "R002 Through", {"CAR": 2}, ("S", "N"), state=state)
        book = self.report()
        self.assertEqual([r["total"] for r in book["TMC junction hourly"]], [48, None, None])
        self.assertEqual([r["total"] for r in book["TMC approach hourly"]], [40, 8, 40, None, 40, None])
        for index in (6, 11):
            quarter = book["TMC junction 15"][index]
            self.assertEqual(quarter["coverage"], "partial")
            self.assertIsNone(quarter["total"])
            self.assertIsNone(quarter["class_CAR"])
        for name in ("TMC peaks", "TMC peak movements", "TMC peak approaches"):
            for row in book[name]:
                if row["period"] == "AM":
                    self.assertEqual(row["coverage"], "partial")
                    self.assertIsNone(row["total"])
                    self.assertIsNone(row["peak_start"])

    def test_both_weaving_sites_days_and_ties_remain_independent(self):
        for n in (1, 2):
            for day in (0, 1):
                for hour in (6, 12, 17):
                    for i in range(12):
                        at = TUESDAY.replace(hour=hour) + timedelta(days=day, minutes=i * 15)
                        self.row(at, "R001 Weave", {"BUS": n * day}, ("Ramp", "Main"),
                                 kind="OD", site=f"F09-TMC-{n}")
        report = self.report()
        self.assertEqual(len(report["TMC peaks"]), 12)
        self.assertEqual(len(report["Movement plan"]), 2)
        for row in report["TMC peaks"]:
            self.assertEqual(row["kind"], "OD")
            self.assertEqual(row["coverage"], "complete")
            self.assertEqual(row["peak_start"], {"AM": "06:00", "Midday": "12:00", "PM": "17:00"}[row["period"]])
            expected = 0 if row["date_local"] == "2027-01-12" else 4 * int(row["location_id"][-1])
            self.assertEqual((row["total"], row["class_BUS"], row["class_UNKNOWN"]), (expected, expected, 0))

    def test_chart_sources_withhold_incomplete_averages_without_converting_gaps_to_zeros(self):
        monday = TUESDAY.replace(day=11, hour=0)
        for i in range(672):
            at = monday + timedelta(minutes=15 * i)
            self.row(at, "forward", {"CAR": i // 96, "BUS": 1}, ("", ""), site="L", kind="ATC")
            self.row(at, "reverse", {}, ("", ""), site="L", kind="ATC",
                     state="missing" if i == 671 else "complete")
        chart = self.report()["ATC charts"]
        self.assertEqual(len(chart), 54)
        self.assertEqual({r["vehicles"] for r in chart[:24]}, {16.0})
        self.assertEqual([(r["label"], r["vehicles"]) for r in chart[24:27]],
                         [("BUS", 672), ("CAR", 2016), ("UNKNOWN", 0)])
        self.assertEqual({r["vehicles"] for r in chart[27:50]}, {0})
        for row in chart[50:]:
            self.assertEqual(row["complete_days"], 6)
            self.assertEqual(row["coverage"], "partial")
            self.assertIsNone(row["vehicles"])

    def test_empty_schedule_has_no_artwork_or_phantom_zeros(self):
        self.assertEqual(self.report(), {})

    def test_actual_archive_embeds_all_direction_charts_and_all_video_sites(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        # Include the full eight-site survey and two counter directions.
        self.plan.sites = [s for s in self.plan.sites if s.kind != "ATC" or s.id == "F02-ATC-1"]
        self.plan.mapping.tube_classes = MAPPING["tube_classes"]
        (home / "hsr.json").write_text(self.plan.model_dump_json())
        (home / "cameras.json").write_text(self.config.model_dump_json())
        with package(home) as handover, ZipFile(handover) as archive:
            contents = BytesIO(archive.read("survey.xlsx"))
            book = load_workbook(contents)
            self.addCleanup(book.close)
            self.assertIn("TMC peak movements", book.sheetnames)
            self.assertEqual(len(book["Movement plan"]._images), 8)
            self.assertEqual(len(book["Movement plan"].row_breaks.brk), 7)
            self.assertEqual(len(book["ATC charts"].row_breaks.brk), 1)
            self.assertFalse(book["ATC charts"].sheet_properties.pageSetUpPr.fitToPage)
            self.assertIn("$I$17", book["Movement plan"].print_area)
            self.assertIn("$I$55", book["ATC charts"].print_area)
            charts = book["ATC charts"]._charts
            self.assertEqual(len(charts), 4)
            for chart, (first, last) in zip(charts, [(2, 25), (26, 28), (29, 52), (53, 55)], strict=True):
                series = chart.series[0]
                self.assertEqual(series.val.numRef.f, f"'ATC charts'!$H${first}:$H${last}")
                self.assertEqual(series.cat.strRef.f, f"'ATC charts'!$E${first}:$E${last}")
            for sheet in ("Movement plan", "ATC charts", "TMC peaks"):
                source = StringIO(archive.read(f"{sheet}.csv").decode())
                self.assertEqual(list(csv.reader(source)), [
                    ["" if x is None else str(x) for x in row] for row in book[sheet].values
                ])
            self.assertEqual(book["TMC peaks"].max_row, 8 * 2 * 3 + 1)
            self.assertEqual(book["TMC approach 15"].max_row, 8 * 2 * 36 * 2 + 1)
            self.assertTrue(all(r[5] == "missing" and r[6] is None for r in list(book["TMC peaks"].values)[1:]))
