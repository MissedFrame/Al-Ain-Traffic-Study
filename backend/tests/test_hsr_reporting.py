"""Private disposable HSR fixtures. No live cameras, footage or survey databases."""

import csv
from datetime import datetime, timedelta
import hashlib
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from openpyxl import load_workbook

from traffic_api.hsr_reporting import atc_rows, atc_status, build_package, import_atc

START = "2027-01-12T06:00:00+04:00"
HEAD = b"link_id,start_local,direction,vehicle_class,count\n"
OBS = b"L,2027-01-12 06:00,forward,A,0\n"
MAP = dict(
    video_classes=dict(LV="CAR", MV="BUS", HV="TRUCK", MC="BIKE", UNKNOWN="UNKNOWN"),
    tube_classes=dict(A="CAR", B="CAR", C="BUS"),
)


def interval(kind="ATC", move="forward", coverage="missing", **kwargs):
    return dict(kind=kind, location_id="L", start_local=START, movement=move, coverage=coverage, **kwargs)


def read(z, name):
    return list(csv.DictReader(StringIO(z.read(name).decode("utf-8"))))


class HsrReportingTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()

    def delivery(self, intervals=(), events=(), settings=MAP, **kwargs):
        f = self.enterContext(
            build_package(
                self.home, project_id="HSR", intervals=intervals, events=events, settings=settings, **kwargs
            )
        )
        return self.enterContext(ZipFile(f))

    def test_vendor_columns_raw_identity_and_duplicate_refusal(self):
        raw = b"\xef\xbb\xbflink,from,direction,vehicle_class,count,station\n" + OBS.rstrip() + b",abc\n"
        kwargs = dict(
            column_map={"start_local": "from", "link_id": "link"},
            source_name="vendor.csv",
            allowed_links={"L"},
        )
        item = import_atc(self.home, raw, **kwargs)
        self.assertFalse(item["duplicate"])
        self.assertTrue(import_atc(self.home, raw, **kwargs)["duplicate"])
        self.assertEqual(item["sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(atc_status(self.home)["rows"], 1)
        expected = dict(link_id="L", start_local=START, direction="forward", vehicle_class="A", count=0)
        self.assertEqual(list(atc_rows(self.home)), [expected])
        with self.assertRaises(ValueError):
            import_atc(self.home, HEAD + OBS.replace(b"forward", b"reverse") + OBS)
        self.assertEqual(list(atc_rows(self.home)), [expected])
        z = self.delivery([interval()])
        self.assertEqual(z.read("raw/tubes/" + item["sha256"] + ".csv"), raw)
        self.assertEqual(json.loads(z.read("raw/tubes.json"))[0]["column_map"]["link_id"], "link")

    def test_bad_rows_atomic_empty_after_failure(self):
        data = [
            HEAD,
            HEAD + OBS + OBS,
            HEAD + OBS[:-2] + b"-1",
            HEAD + OBS[:-2] + b"3.0",
            HEAD + OBS + b"\xff",
            HEAD + OBS.replace(b"06:00", b"06:01"),
            HEAD + OBS.replace(b"06:00", b"06:00:00Z"),
            HEAD + OBS.replace(b"06:00", b"06:00:00.0000001"),
            HEAD + OBS.replace(b"06:00", b"06:00+01:00"),
            HEAD + OBS.replace(b",A,", b",@bad,"),
            HEAD + OBS.replace(b"forward", b""),
            HEAD + OBS + b"missing",
            HEAD + OBS.replace(b"12 ", b"32 "),
        ]
        for value in data:
            with self.subTest(value=value), self.assertRaises(ValueError):
                import_atc(self.home, value)
        for kwargs in (
            dict(source_name="../in.csv"),
            dict(column_map={"class": "A"}),
            dict(allowed_links={"other"}),
            dict(allowed_directions={"outbound"}),
        ):
            with self.assertRaises(ValueError):
                import_atc(self.home, HEAD + OBS, **kwargs)
        self.assertEqual(atc_status(self.home), dict(rows=0, links=[], files=[]))

    def test_atc_missing_partial_zero_and_class_rollup(self):
        entries = [interval(), interval(move="south"), interval(move="reverse"), interval(move="west")]
        import_atc(
            self.home,
            HEAD
            + OBS
            + OBS.replace(b"A,0", b"B,0")
            + OBS.replace(b"A,0", b"C,0")
            + OBS.replace(b"forward,A,0", b"reverse,A,2")
            + OBS.replace(b"forward,A,0", b"reverse,C,3")
            + OBS.replace(b"forward,A,0", b"west,A,1")
            + OBS.replace(b"forward,A,0", b"west,B,2")
            + OBS.replace(b"forward,A,0", b"west,C,0")
            + OBS.replace(b"forward,A,0", b"west,D,5")
            + OBS.replace(b"forward,A,0", b"east,A,5"),
        )
        z = self.delivery(entries)
        rows = {r["direction"]: r for r in read(z, "ATC.csv")}
        self.assertEqual(rows["forward"]["observed_total"], "0")
        self.assertEqual(rows["forward"]["coverage"], "complete")
        self.assertEqual(rows["south"]["observed_total"], "")
        self.assertEqual(rows["south"]["coverage"], "missing")
        self.assertEqual(rows["reverse"]["coverage"], "partial")
        self.assertEqual(rows["reverse"]["class_CAR"], "")
        self.assertEqual(rows["reverse"]["class_BUS"], "3")
        self.assertEqual(rows["west"]["class_CAR"], "3")
        self.assertEqual(rows["west"]["class_UNKNOWN"], "5")
        self.assertNotIn("east", rows)
        quality = json.loads(z.read("quality.json"))
        self.assertEqual(quality["issues"]["off_schedule_tube_rows"], 1)
        self.assertEqual(quality["issues"]["unknown_vehicles"], 5)
        self.assertFalse(quality["certified"])

    def test_inferred_tube_labels_include_all_uploads_and_preserve_unknown(self):
        other = OBS.replace(b"forward,A,0", b"east,unknown,1")
        import_atc(self.home, HEAD + OBS + other)
        z = self.delivery([interval()], settings={})
        row = read(z, "ATC.csv")[0]
        self.assertEqual(row["coverage"], "partial")
        self.assertEqual(row["missing_source_classes"], "unknown")
        self.assertEqual(row["class_UNKNOWN"], "")
        self.assertEqual(json.loads(z.read("class-map.json"))["tube_classes"]["unknown"], "UNKNOWN")
        self.assertEqual(json.loads(z.read("manifest.json"))["video_time_basis"], "exit_gate")

    def test_excess_classes_rejected_before_any_observations_commit(self):
        data = HEAD + b"".join(OBS.replace(b",A,", f",{i},".encode()) for i in range(129))
        with self.assertRaisesRegex(ValueError, "128"):
            import_atc(self.home, data)
        self.assertEqual(list(atc_rows(self.home)), [])

    def test_video_weaving_shares_and_quality(self):
        a = interval("OD", "N-S", "complete", origin="N", destination="S")
        b = interval("OD", "N-W", "complete", origin="N", destination="W")
        c = interval("TMC", "E-W", "partial")
        d = interval("TMC", "E-S", "complete")
        e = interval("TMC", "S-E", "missing")
        events = [
            dict(a, study_class="LV"),
            dict(b, study_class="HV"),
            dict(b, study_class="MC"),
            dict(b, study_class="UNKNOWN"),
            dict(c, study_class="BUS"),
            dict(a, destination="X"),
            dict(a, movement="other"),
        ]
        z = self.delivery([a, b, c, d, e], iter(events))
        od = read(z, "OD.csv")
        self.assertEqual([r["origin_share_pct"] for r in od], ["25.0", "75.0"])
        tmc = read(z, "TMC.csv")
        self.assertEqual([r["observed_total"] for r in tmc], ["0", "1", ""])
        self.assertEqual(tmc[1]["class_UNKNOWN"], "1")
        audit = json.loads(z.read("quality.json"))["issues"]
        self.assertEqual(
            [audit[k] for k in ["route_mismatches", "off_schedule_video_events", "unknown_vehicles"]],
            [1, 1, 2],
        )
        self.assertEqual(len(z.read("raw/video-events.ndjson").splitlines()), 7)
        with BytesIO(z.read("survey.xlsx")) as file:
            book = load_workbook(file)
            self.assertEqual(book["TMC"]["G2"].value, 0)
            self.assertIsNone(book["TMC"]["G4"].value)
            self.assertTrue(all(cell.data_type != "f" for sheet in book for row in sheet for cell in row))
            book.close()
        partial = self.delivery([a, dict(b, coverage="partial")], events[:2])
        self.assertTrue(all(r["origin_share_pct"] == "" for r in read(partial, "OD.csv")))

    def test_zip_streaming_and_integrity_inventory(self):
        video = self.home / "selected.mp4"
        video.write_bytes(b"x" * (2 * 1024**2 + 19))
        stream = BytesIO(b"{}\n" * 500000)
        z = self.delivery(
            raw_files={"one/c.mp4": video}, extras={"shift/evidence.json": b"{}", "events.ndjson": stream}
        )
        self.assertEqual(z.read("handover/events.ndjson"), stream.getvalue())
        self.assertIsNone(z.testzip())
        self.assertEqual(z.read("raw/video/one/c.mp4"), video.read_bytes())
        self.assertEqual(z.read("handover/shift/evidence.json"), b"{}")
        doc = json.loads(z.read("manifest.json"))
        self.assertEqual(doc["raw_video_files"], 1)
        self.assertEqual({r["path"] for r in doc["files"]}, set(z.namelist()) - {"manifest.json"})
        for item in doc["files"]:
            content = z.read(item["path"])
            self.assertEqual(len(content), item["size_bytes"])
            self.assertEqual(hashlib.sha256(content).hexdigest(), item["sha256"])
        self.assertNotIn(str(self.home), z.read("manifest.json").decode())

    def test_unsafe_and_inconsistent_input_refused(self):
        for bad in ["../../bad", "C:/path", "a\\b.txt", "a//b.csv", "/abs", "con.txt", "a:stream"]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.delivery(extras={bad: b"x"})
        for kwargs in (
            dict(intervals=[interval(), interval()]),
            dict(settings=dict(tube_classes={"A": "=1+1"})),
            dict(settings=dict(video_classes={"UNKNOWN": "LV"})),
            dict(intervals=[interval(move="@cmd")]),
        ):
            with self.assertRaises(ValueError):
                self.delivery(**kwargs)
        video = self.home / "closed.mp4"
        video.write_bytes(b"video")
        with patch("traffic_api.hsr_package.shutil.disk_usage") as usage:
            usage.return_value.free = 1024
            with self.assertRaisesRegex(ValueError, "reserve"):
                self.delivery(raw_files={"closed.mp4": video})
        os.link(video, self.home / "duplicate.mp4")
        with self.assertRaises(ValueError):
            self.delivery(raw_files={"closed.mp4": video})

    def test_seven_days_22_links(self):
        first = datetime.fromisoformat(START)

        def grid():
            for n in range(22):
                for i in range(7 * 24 * 4):
                    yield dict(
                        interval(),
                        location_id=f"link{n}",
                        start_local=(first + timedelta(minutes=i * 15)).isoformat(),
                    )

        z = self.delivery(grid())
        self.assertEqual(len(z.read("ATC.csv").splitlines()), 14785)
        self.assertEqual(json.loads(z.read("quality.json"))["coverage"]["ATC"]["missing"], 14784)
