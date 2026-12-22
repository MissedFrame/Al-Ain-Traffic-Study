"""Synthetic equipment exports only. Each test uses a disposable field home."""

from datetime import date
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from fastapi import FastAPI
from fastapi.testclient import TestClient

from traffic_api import hsr_atc as tubes
from traffic_api.hsr_api import survey_router
from traffic_api.hsr_counter import MAX_PROFILE, ingest_counter
from traffic_api.hsr_project import template
from traffic_api.hsr_reporting import build_package

SITE = "F02-ATC-1"
HEADER = b"Site,At,Dir,Total,Cars,Trucks\r\n"
ROW = b"F02-ATC-1,2027-01-11T00:00,1,5,5,0\r\n"
NATIVE = b"\x00\xfe\xffNATIVE-DEMO\x00"
NATIVE_HASH = sha256(NATIVE).hexdigest()


class CounterTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        plan, _ = template(date(2027, 1, 11))
        self.plan = plan
        self.site = next(s for s in plan.sites if s.id == SITE)
        plan.sites = [self.site]
        plan.mapping.tube_classes = dict(car="LV", truck="HV")
        (self.home / "hsr.json").write_text(plan.model_dump_json(), encoding="utf-8")
        self.storage = plan.storage(self.home)
        self.profile = dict(
            schema_version=1, link_id=SITE, counter_model="Demo", serial="T1",
            operator="Reviewer", calibration_reference="CAL-1", clock_reference="CLK-1",
            interval_minutes=15, time_basis="Dubai", timestamp="start",
            columns=dict(link="Site", timestamp="At", direction="Dir", total="Total"),
            directions={"1": "forward", "2": "reverse"}, classes=dict(Cars="car", Trucks="truck"),
        )

    def upload(self, data=HEADER + ROW, *, profile=None, **kwargs):
        return ingest_counter(
            self.home, SITE, data, "counter.csv", self.profile if profile is None else profile, **kwargs
        )

    def package(self):
        return build_package(
            self.storage, project_id=self.plan.project_id,
            intervals=[
                dict(kind="ATC", location_id=SITE, start_local="2027-01-11T00:00:00+04:00",
                     movement=d, coverage="missing")
                for d in self.site.directions
            ],
            events=[], settings=self.plan.mapping.model_dump(), reserve_gib=1, plan=self.plan,
        )

    def test_original_csv_native_and_audit_roundtrip_with_explicit_zero(self):
        self.profile.update(native_sha256=NATIVE_HASH, expected_total=10)
        raw = b"\xef\xbb\xbf" + HEADER + ROW + ROW.replace(b",1,5,5,0", b",2,5,1,4")
        kwargs = dict(native=NATIVE, native_name="trial.dat")
        item = self.upload(raw, profile=json.dumps(self.profile).encode(), **kwargs)
        self.assertFalse(item["duplicate"])
        self.assertTrue(self.upload(raw, **kwargs)["duplicate"])
        self.assertEqual(item["rows"], 4)
        audit = item["counter"]
        self.assertEqual(audit["source_rows"], 2)
        self.assertEqual(audit["class_totals"], {"car": 6, "truck": 4})
        self.assertEqual(audit["direction_totals"], {"forward": 5, "reverse": 5})
        self.assertEqual(audit["direction_quarters"], {"forward": 1, "reverse": 1})
        self.assertEqual([row["count"] for row in tubes.atc_rows(self.storage)], [5, 0, 1, 4])
        with self.package() as f, ZipFile(f) as z:
            source, = json.loads(z.read("raw/tubes.json"))
            self.assertEqual(z.read(source["path"]), raw)
            meta = source["counter"]
            self.assertEqual(z.read(meta["native_path"]), NATIVE)
            self.assertEqual(meta["native_path"], f"raw/tubes/{NATIVE_HASH}.bin")
            self.assertEqual(meta["native_name"], "trial.dat")
            self.assertEqual(meta["profile"]["serial"], "T1")
            self.assertEqual(meta["profile"]["calibration_reference"], "CAL-1")
            self.assertEqual(meta["audit"], audit)
            self.assertEqual(json.loads(z.read("quality.json"))["coverage"]["ATC"]["complete"], 2)
            self.assertNotIn("counter", json.loads(z.read("submission-check.json"))["blockers"])

    def test_dashboard_profile_import_and_diagnostics(self):
        app = FastAPI()
        app.include_router(survey_router(self.home, lambda: None, {}))
        raw = b"\xef\xbb\xbf" + HEADER + ROW
        body = dict(site_id=SITE, filename="trial.csv", csv=raw.decode(), profile=json.dumps(self.profile))
        with TestClient(app) as client:
            bad = client.post("/hsr/tubes", json={**body, "profile": "{}"})
            self.assertEqual(bad.status_code, 422)
            self.assertIn("schema_version", bad.json()["detail"])
            mismatch = client.post("/hsr/tubes", json={**body, "csv": raw.decode().replace("5,5", "8,5")})
            self.assertEqual(mismatch.status_code, 422)
            self.assertIn("class sum", mismatch.json()["detail"])
            response = client.post("/hsr/tubes", json=body)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["sha256"], sha256(raw).hexdigest())
            self.assertEqual(response.json()["counter"]["total"], 5)
            self.assertTrue(client.post("/hsr/tubes", json=body).json()["duplicate"])
            self.assertEqual(client.get("/hsr").json()["sites"][0]["partial"], 1)

    def test_utc_end_times_and_out_of_order_five_minute_fragments(self):
        self.profile.update(interval_minutes=5, time_basis="UTC", timestamp="end")
        data = HEADER + b"".join(
            ROW.replace(b"2027-01-11T00:00", b"2027-01-10T20:" + t + b":00Z")
            for t in (b"15", b"05", b"10")
        )
        item = self.upload(data)
        self.assertEqual(item["counter"]["total"], 15)
        self.assertEqual(item["counter"]["direction_quarters"], {"forward": 1})
        cells = list(tubes.atc_rows(self.storage))
        self.assertEqual(cells[0]["start_local"], "2027-01-11T00:00:00+04:00")
        self.assertEqual([c["count"] for c in cells], [15, 0])

    def test_short_intervals_month_first_and_tab_delimited(self):
        self.profile.update(date_format="month_first", delimiter="\t")
        for minute, step in ((0, 1), (15, 3)):
            self.profile.update(interval_minutes=step)
            rows = b"".join(
                ROW.replace(b"2027-01-11T00:00", f"01/11/2027 00:{t:02}".encode())
                for t in range(minute, minute + 15, step)
            )
            result = self.upload((HEADER + rows).replace(b",", b"\t"))
            self.assertEqual(result["counter"]["total"], 5 * (15 // step))
        self.assertEqual(tubes.atc_status(self.storage)["rows"], 4)

    def test_equipment_alias_serial_custom_date_and_end_at_survey_boundary(self):
        self.profile.update(
            source_link="E-12", delimiter=";", date_format="day_first",
            timestamp="end", ignored_columns=["Comments"],
        )
        self.profile["columns"]["serial"] = "SN"
        raw = (
            b"Cars;Trucks;Dir;Site;SN;Total;At;Comments\n"
            b'0;8;2;E-12;T1;8;18/01/2027 00:00+04:00;"end;week"\n'
        )
        with self.assertRaisesRegex(ValueError, "serial"):
            self.upload(raw.replace(b";T1;", b";T2;"))
        item = self.upload(raw)
        self.assertEqual(item["counter"]["class_totals"], {"car": 0, "truck": 8})
        self.assertEqual(next(tubes.atc_rows(self.storage))["start_local"], "2027-01-17T23:45:00+04:00")

    def test_missing_or_duplicate_subintervals_rejected(self):
        self.profile.update(interval_minutes=5)
        valid = ROW + ROW.replace(b"00:00", b"00:05") + ROW.replace(b"00:00", b"00:10")
        for extra in (ROW, ROW.replace(b"00:00", b"00:15"), ROW.replace(b",1,", b",2,")):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.upload(HEADER + valid + extra)
        self.assertEqual(tubes.atc_status(self.storage)["rows"], 0)

    def test_malformed_or_unreconciled_rows_leave_no_data(self):
        for raw in (
            b"", HEADER, HEADER + ROW + ROW, HEADER + b"\xff",
            HEADER.replace(b"Trucks", b"Cars") + ROW,
            HEADER + ROW.replace(b"00:00", b"00:05"),
            HEADER + ROW.replace(b"00:00", b"00:00:00.0000001"),
            HEADER + ROW.replace(b"00:00", b"00:00Z"),
            HEADER + ROW.replace(b"01-11", b"01-10"),
            HEADER + ROW.replace(b"01-11", b"01-18"),
            HEADER + ROW.replace(b"01-11", b"02-30"),
            HEADER + ROW.replace(b"F02", b"F03"),
            HEADER + ROW.replace(b",1,", b",3,"),
            HEADER + ROW.replace(b",5,5", b",6,5"),
            HEADER + ROW.replace(b",0", b",-1"),
            HEADER + ROW.replace(b",0", b",0.0"),
            HEADER + ROW.replace(b",0", b","),
            HEADER + ROW.replace(b",0", b""),
            HEADER + ROW.replace(b",0", b",0,other"),
        ):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                self.upload(raw)
        self.assertEqual(tubes.atc_status(self.storage)["files"], [])

    def test_invalid_profile_and_ambiguous_maps(self):
        for change in (
            dict(schema_version=True), dict(schema_version=2), dict(unexpected=True),
            dict(expected_total=0), dict(interval_minutes=10), dict(interval_minutes=True),
            dict(link_id="other"), dict(directions={"1": "reverse"}),
            dict(directions={"1": "forward", "2": "forward"}),
            dict(classes={"Cars": "car", "Trucks": "car"}),
            dict(classes={"Cars": "car", "Trucks": "bus"}),
            dict(classes={"Cars": "car", "UNKNOWN": "truck"}),
            dict(calibration_reference=" "), dict(clock_reference="=HYPERLINK"),
            dict(columns={**self.profile["columns"], "serial": "Cars"}),
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.upload(profile={**self.profile, **change})
        for profile in (b"\xff", b"[]" * MAX_PROFILE, b'{"schema_version":1,"schema_version":1}', b"["):
            with self.assertRaises(ValueError):
                self.upload(profile=profile)
        self.assertEqual(tubes.atc_status(self.storage)["rows"], 0)

    def test_provenance_binding_and_replayed_profile(self):
        with self.assertRaises(ValueError):
            self.upload(native=NATIVE, native_name="trial.raw")
        self.profile.update(native_sha256=NATIVE_HASH)
        for payload in ({}, dict(native=NATIVE, native_name="../bad"),
                        dict(native=NATIVE + b".", native_name="trial.raw")):
            with self.assertRaises(ValueError):
                self.upload(**payload)
        kwargs = dict(native=NATIVE, native_name="trial.raw")
        self.upload(**kwargs)
        with self.assertRaisesRegex(ValueError, "another CSV"):
            self.upload(HEADER + ROW.replace(b",1,", b",2,"), **kwargs)
        self.profile["operator"] = "Another operator"
        with self.assertRaisesRegex(ValueError, "different"):
            self.upload(**kwargs)
        self.assertEqual(tubes.atc_status(self.storage)["rows"], 2)

    def test_canonical_and_counter_overlap_roll_back_in_both_directions(self):
        header = b"link_id,start_local,direction,vehicle_class,count\n"
        cell = b"F02-ATC-1,2027-01-11 00:00,reverse,truck,1\n"
        tubes.import_atc(self.storage, header + cell)
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            self.upload(HEADER + ROW + ROW.replace(b",1,", b",2,"))
        self.assertEqual(tubes.atc_status(self.storage)["rows"], 1)
        self.upload()
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            tubes.import_atc(self.storage, header + cell.replace(b"reverse", b"forward"))
        self.assertEqual(tubes.atc_status(self.storage)["rows"], 3)
        with self.package() as f, ZipFile(f) as z:
            records = json.loads(z.read("raw/tubes.json"))
            self.assertEqual(sum("counter" in r for r in records), 1)
            self.assertFalse(any(p.endswith(".bin") for p in z.namelist()))
            self.assertIn("counter", json.loads(z.read("submission-check.json"))["blockers"])

    def test_corrupt_native_or_cells_block_replay_and_export(self):
        self.profile.update(native_sha256=NATIVE_HASH)
        kwargs = dict(native=NATIVE, native_name="trial.raw")
        self.upload(**kwargs)
        for table, field, value, original in (
            ("counter_native", "content", b"damaged", NATIVE),
            ("observations", "count", 42, 0),
        ):
            with tubes.snapshot(self.storage, create=True) as db:
                db.execute(f"UPDATE {table} SET {field}=? WHERE {field}=?", (value, original))
            with self.assertRaisesRegex(ValueError, "integrity"):
                self.upload(**kwargs)
            with self.assertRaisesRegex(ValueError, "integrity"):
                self.package().close()
            with tubes.snapshot(self.storage, create=True) as db:
                db.execute(f"UPDATE {table} SET {field}=? WHERE {field}=?", (original, value))

    def test_changed_calibration_reference_refuses_export(self):
        self.upload()
        with tubes.snapshot(self.storage, create=True) as db:
            db.execute("UPDATE uploads SET column_map=replace(column_map, 'CAL-1', 'CAL-2')")
        with self.assertRaisesRegex(ValueError, "metadata failed integrity"):
            self.package().close()

    def test_complete_week_in_both_directions(self):
        rows = [
            f"{SITE},{start.isoformat()},{code},5,3,2\r\n"
            for start in self.plan.quarters(self.site) for code in ("1", "2")
        ]
        result = self.upload(HEADER + "".join(rows).encode())
        self.assertEqual(result["rows"], 2688)
        self.assertEqual(result["counter"]["total"], 6720)
        self.assertEqual(result["counter"]["direction_quarters"], dict(forward=672, reverse=672))
