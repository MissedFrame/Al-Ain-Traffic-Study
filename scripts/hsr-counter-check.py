"""Rehearse seven synthetic days on 22 ATC links. Never use a live field directory."""

from contextlib import redirect_stdout
import csv
from datetime import date
from hashlib import file_digest, sha256
from io import BytesIO, StringIO
import json
from pathlib import Path
import runpy
import sys
from time import monotonic
from uuid import uuid4
from zipfile import ZipFile

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "backend/src")]

from traffic_api.hsr_atc import atc_status, project_directory
from traffic_api.hsr_counter import ingest_counter
from traffic_api.hsr_project import template
from traffic_api.hsr_survey import collect

MONDAY = date(2027, 1, 11)
REPORTING = dict(car="CAR", van="VAN", bus="BUS", motorcycle="MC", rigid2="RIGID2",
                 rigid3="RIGID3", articulated="ARTIC3PLUS", UNKNOWN="UNKNOWN")
QUARTERS = 22 * 7 * 96 * 2
PEAKS = {"AM": "06:15", "Midday": "12:15", "PM": "17:15"}
DAILY = {"12": 482, "16": 640, "24": 960}


def check(valid, message):
    if not valid:
        raise AssertionError(message)


def cli(*args):
    """Exercise the same import, export and integrity commands used by the operator."""
    saved = sys.argv
    output = StringIO()
    try:
        sys.argv = [str(ROOT / "scripts/hsr-survey.py"), *map(str, args)]
        with redirect_stdout(output):
            runpy.run_path(sys.argv[0], run_name="__main__")
    finally:
        sys.argv = saved
    return output.getvalue()


def source(plan, site, expected):
    # Every three-hour window has one 44-vehicle peak starting at quarter two.
    # The net deviation over each entire window is zero.
    pattern = (-1, 1, 1, 1, 1, -1, -1, -1, 0, 0, 0, 0)
    data = StringIO(newline="")
    writer = csv.writer(data)
    writer.writerow(["Site", "At", "Dir", "Total", *REPORTING])
    for stamp in plan.quarters(site):
        index = stamp.hour * 4 + stamp.minute // 15
        delta = sum(pattern[index - start] for start in (24, 48, 68) if start <= index < start + 12)
        for code, direction in enumerate(site.directions, 1):
            counts = ((4 + delta, 1, 1, 1, 1, 1, 1, 0) if code == 1
                      else (1 + delta, 1, 1, 1, 1, 2, 3, 0))
            expected[site.id, stamp.isoformat(), direction] = counts
            writer.writerow([site.id, stamp.isoformat(), code, sum(counts), *counts])
    native = b"\x00\xfeSYNTHETIC-COUNTER\x00" + site.id.encode()
    profile = dict(
        schema_version=1, link_id=site.id, counter_model="Synthetic ATC", serial="DEMO-" + site.id,
        operator="Simulation", calibration_reference="SIM-CAL", clock_reference="SIM-CLK",
        interval_minutes=15, time_basis="Dubai", timestamp="start",
        columns=dict(link="Site", timestamp="At", direction="Dir", total="Total"),
        directions={"1": "forward", "2": "reverse"}, classes={key: key for key in REPORTING},
        expected_total=13440, native_sha256=sha256(native).hexdigest(),
    )
    return data.getvalue().encode("utf-8-sig"), native, json.dumps(profile, indent=2).encode()


def import_all(home, plan):
    expected = {}
    folder = home / "sources"
    folder.mkdir()
    for i, site in enumerate(plan.sites):
        raw, native, profile = source(plan, site, expected)
        csv_file, binary, mapping = (folder / (site.id + ext) for ext in (".csv", ".raw", ".json"))
        for path, data in ((csv_file, raw), (binary, native), (mapping, profile)):
            with path.open("xb") as stream:
                stream.write(data)
        if i == 0:
            result = json.loads(cli(
                "import", "--home", home, "--link", site.id, "--csv", csv_file,
                "--profile", mapping, "--native", binary,
            ))
            check(not result["duplicate"], "Expected a fresh CLI import")
        receipt = ingest_counter(
            home, site.id, raw, csv_file.name, profile, native=native, native_name=binary.name,
        )
        check(receipt["duplicate"] == (i == 0), "Replay result disagrees with the first CLI import")
        check(receipt["rows"] == 1344 * len(REPORTING) and receipt["counter"]["total"] == 13440, "Invalid link totals")
    status = atc_status(plan.storage(home))
    check(status["rows"] == QUARTERS * len(REPORTING), "Incorrect normalized observation count")
    report, _ = collect(home, plan, None)
    check(len(report["sites"]) == 22 and all(s["complete"] == 672 for s in report["sites"]),
          "Unexpected dashboard coverage")
    return expected


def verify_tables(z, expected):
    def rows(name):
        return csv.DictReader(StringIO(z.read("ATC" + name + ".csv").decode("utf-8-sig")))

    total = 0
    for row in rows(""):
        counts = expected.pop((row["location_id"], row["start_local"], row["direction"]))
        check(row["coverage"] == "complete" and int(row["observed_total"]) == sum(counts),
              "Missing or inconsistent direction quarter")
        check(tuple(int(row["class_" + code]) for code in REPORTING.values()) == counts,
              "Incorrect class or direction mapping")
        total += sum(counts)
    check(not expected and total == 295680, "Missing intervals or incorrect vehicle count")
    hourly = list(rows(" hourly"))
    check(len(hourly) == 7392 and sum(int(r["total"]) for r in hourly) == total, "Incorrect hourly totals")
    peaks = list(rows(" peaks"))
    check(len(peaks) == 924 and all(
        r["peak_start"] == PEAKS[r["period"]] and int(r["hour_total"]) == 44 for r in peaks
    ), "Incorrect peak hour or volume")
    daily = list(rows(" daily"))
    check(len(daily) == 924 and all(int(r["total"]) == DAILY[r["hours"]] for r in daily),
          "Incorrect daily window")
    averages = list(rows(" averages"))
    check(len(averages) == 396 and all(
        float(r["mean"]) == DAILY[r["hours"]] and r["complete"] == r["expected"] for r in averages
    ), "Incorrect average or day coverage")
    return dict(vehicles=total, hourly=len(hourly), peaks=len(peaks), daily=len(daily), averages=len(averages))


def verify_delivery(home, path, expected):
    receipt = json.loads(cli("verify", "--zip", path))
    with ZipFile(path) as z:
        items = json.loads(z.read("raw/tubes.json"))
        check(len(items) == 22, "Missing or duplicate counter files")
        for item in items:
            meta = item["counter"]
            link = meta["profile"]["link_id"]
            check(z.read(item["path"]) == (home / "sources" / (link + ".csv")).read_bytes(), "CSV changed")
            check(z.read(meta["native_path"]) == (home / "sources" / (link + ".raw")).read_bytes(),
                  "Native evidence changed")
        submission = json.loads(z.read("submission-check.json"))
        blockers = set(submission["blockers"])
        check(not submission["certified"] and {"authority", "scope"} <= blockers, "Draft status lost")
        check(blockers.isdisjoint({"coverage", "counter"}), "Incomplete counter evidence")
        workbook = load_workbook(BytesIO(z.read("survey.xlsx")), read_only=True)
        try:
            check({"Submission", "ATC hourly", "ATC peaks", "ATC daily", "ATC averages", "Raw ATC", "ATC charts"}
                  <= set(workbook.sheetnames), "Missing workbook sheets")
        finally:
            workbook.close()
        tables = verify_tables(z, expected)
    with path.open("rb") as f:
        return dict(
            **receipt, sha256=file_digest(f, "sha256").hexdigest(), file=path.name,
            original_csv=len(items), original_native=len(items), submission=submission, tables=tables,
        )


def main():
    base = project_directory(ROOT / "output" / "hsr-counter-checks")
    home = base / str(uuid4())
    home.mkdir(exist_ok=False)
    print("Synthetic ATC drill folder", home, flush=True)
    started = monotonic()
    plan, _ = template(MONDAY)
    plan.sites = [s for s in plan.sites if s.kind == "ATC"]
    plan.name = "Synthetic counter rehearsal"
    plan.mapping.tube_classes = REPORTING.copy()
    with (home / "hsr.json").open("x", encoding="utf-8") as f:
        f.write(plan.model_dump_json(indent=2))
    expected = import_all(home, plan)
    imported = monotonic()
    path = home / "synthetic-handover.zip"
    cli("export", "--home", home, "--destination", path)
    result = dict(
        status="passed", scope="Generated ATC records and opaque binary fixtures only",
        first_day=MONDAY.isoformat(), days=7, links=22, directions=2, classes=list(REPORTING),
        direction_quarters=QUARTERS, normalized_cells=QUARTERS * len(REPORTING),
        import_and_coverage_seconds=round(imported - started, 3),
        delivery=verify_delivery(home, path, expected),
        elapsed_seconds=round(monotonic() - started, 3),
    )
    with (home / "summary.json").open("x", encoding="utf-8") as f:
        json.dump(result, f, indent=2)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
