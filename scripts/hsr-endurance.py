"""Accelerated survey rehearsal with generated tube CSVs and a virtual camera clock.

Run in the backend environment:
    python scripts/hsr-endurance.py --output output/hsr-validation/week

The output directory must be new. No live service, device, clock change, model or footage
is involved. Camera commands are inspected in a private catalog. Their video quarters
must remain missing in both the coverage report and the provisional handover.
"""

import argparse
import csv
from datetime import date
from hashlib import file_digest
from io import BytesIO, StringIO
import json
from pathlib import Path
import shutil
import sys
from time import monotonic
from uuid import uuid4
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "backend/src")]

from traffic_api import hsr_schedule as schedule, hsr_survey as survey
from traffic_api.field_store import FieldStore, HEARTBEAT_LIMIT
from traffic_api.hsr_atc import COLUMNS, atc_status
from traffic_api.hsr_project import capture_margins, load_plan, template


LABELS = ("LV", "MV", "HV", "MC")
MONDAY = date(2027, 1, 11)
TUBE_CELLS = 22 * 672 * 2 * len(LABELS)


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def expect_rejection(action, reason):
    try:
        action()
    except ValueError as error:
        if reason.lower() in str(error).lower():
            return
        raise
    raise AssertionError(f"Expected rejection containing {reason}")


def create_plan(home):
    plan, config = template(MONDAY)
    plan.name = "Synthetic HSR rehearsal only"
    plan.project_id = "SYNTHETIC-HSR-WEEK"
    plan.calendar_confirmed = True
    plan.mapping.tube_classes = {label: label for label in LABELS}
    for i, spec in enumerate(config.cameras):
        # This accelerated fixture writes no video. Use a small synthetic admission budget.
        spec.max_mbps = 0.5
        spec.clock_offset_ms = i * 10 - 35
        spec.sync_checked_at = "2027-01-11T20:00:00+04:00"
        spec.sync_uncertainty_ms = 20
        spec.calibration_id = f"synthetic-{i}"
    for name, obj in (("hsr", plan), ("cameras", config)):
        with (home / f"{name}.json").open("x", encoding="utf-8") as stream:
            stream.write(obj.model_dump_json(indent=2))
    plan, config = load_plan(home)
    check(plan.full_scope and not plan.problems(config), "Invalid full-scope fixture")
    config.archive_root(home).mkdir()
    return plan, config


def exercise_scheduler(home, plan, config):
    store = FieldStore(home)
    store.initialize(config)
    windows = sorted({w for site in plan.sites if site.camera_id for w in plan.windows(site)})
    check(len(windows) == 6 and len(config.cameras) == 8, "Expected six eight-camera windows")
    check(
        [(a.weekday(), a.hour, b.hour) for a, b in windows]
        == [(d, h, h + 3) for d in (1, 2) for h in (6, 12, 17)],
        "Wrong peak windows",
    )

    def arm(now):
        # Use the virtual heartbeat only in the isolated database.
        with store.db() as db:
            db.execute("UPDATE service SET updated=? WHERE id=1", (now - HEARTBEAT_LIMIT,))
        expect_rejection(lambda: schedule.change(home, True, now), "Start Field Cameras")
        with store.db() as db:
            db.execute("UPDATE service SET updated=? WHERE id=1", (now,))
        schedule.change(home, True, now)
        expect_rejection(lambda: schedule.change(home, True, now), "Disarm")

    def is_armed():
        with store.db() as db:
            return bool(schedule.armed(db))

    shifts = set()
    before, after = capture_margins(config.cameras[0])
    arm(windows[0][0].timestamp() - before - 60)
    for index, (start, end) in enumerate(windows):
        opening = start.timestamp() - before
        ending = end.timestamp() + after
        if index in (1, 3):
            if index == 3:
                # Simulate the overnight service restart using the production initializer.
                store = FieldStore(home)
                store.initialize(config)
            check(not is_armed(), "Service restart or manual disarm left a schedule active")
            arm(opening - 10)
        schedule.advance(store, config, opening - 1)
        check(all(r["until"] <= opening - 1 for r in store.wanted().values()), "Premature start")
        schedule.advance(store, config, opening)
        early = set(cid for cid, r in store.wanted().items() if r["until"] > opening)
        check(early == {s.camera_id for s in config.cameras if s.clock_offset_ms > 0}, "Clock offsets lost")
        schedule.advance(store, config, opening + 1)
        controls = store.wanted()
        for spec in config.cameras:
            row = controls[spec.camera_id]
            check(row["action"] == "record_analyze" and row["enabled"] == 1, "Analysis not requested")
            check(row["until"] == ending - spec.clock_offset_ms / 1000, "Wrong closing margin")
            check(row["shift_id"] and row["shift_id"] not in shifts, "Shift reused")
            shifts.add(row["shift_id"])
        schedule.advance(store, config, opening + 1)
        schedule.advance(store, config, ending - 1)
        check(store.wanted() == controls, "Repeated tick created duplicate camera work")
        if index == 0:
            schedule.change(home, False, ending - 0.5)
            check(
                not is_armed()
                and all(r["until"] == 0 and r["action"] == "stop" for r in store.wanted().values()),
                "Disarm failed to stop owned recordings",
            )
        schedule.advance(store, config, ending + 1)
        check(all(r["until"] <= ending + 1 for r in store.wanted().values()), "Recording ran late")
    with store.db() as db:
        runs = list(db.execute("SELECT camera,opening,ending,shift FROM hsr_runs"))
    check(not is_armed() and len(runs) == len(shifts) == 48, "Unexpected scheduled run count")
    check({tuple(r)[:3] for r in runs} == set(schedule.deadlines(plan, config)), "Lost deadlines")
    expect_rejection(lambda: schedule.change(home, True, ending + 2), "No remaining")
    store.offline()
    return dict(
        windows=len(windows),
        cameras=8,
        unique_shifts=len(shifts),
        aged_heartbeat_rejected=True,
        duplicate_ticks_ignored=True,
        manual_disarm_verified=True,
        overnight_restart_disarmed=True,
        final_auto_disarm=True,
        clock_offsets_verified=True,
        video_quarters_expected_missing=576,
    )


def csv_bytes(records):
    output = StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(COLUMNS)
    writer.writerows(records)
    return output.getvalue().encode()


def import_week(home, plan):
    expected = {}
    sites = [s for s in plan.sites if s.kind == "ATC"]
    check(len(sites) == 22, "Unexpected link count")
    for i, site in enumerate(sites):
        records = []
        for j, start in enumerate(plan.quarters(site)):
            for d, direction in enumerate(site.directions):
                key = (site.id, start.isoformat(), direction)
                counts = {label: (i + 3 * j + d + 5 * k) % 17 for k, label in enumerate(LABELS)}
                expected[key] = counts
                for label, value in counts.items():
                    record = (*key, label, value)
                    if (i, j, d, label) == (0, 335, 1, "HV"):
                        missing = record
                    else:
                        records.append(record)
        payload = csv_bytes(records)
        receipt = survey.ingest(home, site.id, payload, f"synthetic-{site.id}.csv")
        check(receipt["rows"] == len(records) and not receipt["duplicate"], "Tube import mismatch")
        replay = survey.ingest(home, site.id, payload, f"replay-{site.id}.csv")
        check(replay["duplicate"] and replay["sha256"] == receipt["sha256"], "Replay not idempotent")
    check(atc_status(plan.storage(home))["rows"] == TUBE_CELLS - 1, "Unexpected stored cell count")
    # A mixed repair must roll back its first good row if a later cell already exists.
    expect_rejection(
        lambda: survey.ingest(home, missing[0], csv_bytes([missing, (*missing[:3], "LV", 1)]), "overlap.csv"),
        "Duplicate",
    )
    check(atc_status(plan.storage(home))["rows"] == TUBE_CELLS - 1, "Failed repair was partially committed")
    return expected, missing


def check_coverage(home, plan, config, partial):
    report, _ = survey.collect(home, plan, config)
    check(len(report["sites"]) == 30 and len(report["windows"]) == 6, "Coverage register mismatch")
    check(not report["scheduler_enabled"] and not report["mapping_verified"], "Unexpected approval or arm")
    total = 0
    for site in report["sites"]:
        if site["kind"] == "ATC":
            missing = int(site["id"] == partial)
            check(
                (site["expected"], site["complete"], site["partial"], site["missing"])
                == (672, 672 - missing, missing, 0),
                "Tube coverage failed",
            )
            total += site["complete"]
        else:
            check(
                site["expected"] == site["missing"] == 72 and not site["complete"] and not site["partial"],
                "Scheduled cameras counted as footage",
            )
    return total


def verify_package(path, expected):
    with ZipFile(path) as z:
        manifest = json.loads(z.read("manifest.json"))
        names = z.namelist()
        check(len(names) == len(set(names)) == len(manifest["files"]) + 1, "Duplicate archive members")
        check(
            set(names) - {"manifest.json"} == {f["path"] for f in manifest["files"]},
            "Manifest inventory mismatch",
        )
        for record in manifest["files"]:
            with z.open(record["path"]) as stream:
                check(file_digest(stream, "sha256").hexdigest() == record["sha256"], "Manifest hash mismatch")
            check(z.getinfo(record["path"]).file_size == record["size_bytes"], "Manifest size mismatch")
        quality = json.loads(z.read("quality.json"))
        check(quality == manifest["quality"] and not quality["certified"], "Unexpected certification")
        check(quality["coverage"]["ATC"]["complete"] == 22 * 672 * 2, "Tube quarter count invalid")
        check(
            not manifest["raw_video_files"] and not z.read("raw/video-events.ndjson"), "Unexpected video data"
        )
        check(len(json.loads(z.read("raw/tubes.json"))) == 23, "Replays changed stored file count")
        with ZipFile(BytesIO(z.read("survey.xlsx"))) as workbook:
            check(
                workbook.testzip() is None and "xl/workbook.xml" in workbook.namelist(), "Broken spreadsheet"
            )
        for row in csv.DictReader(StringIO(z.read("ATC.csv").decode())):
            counts = expected.pop((row["location_id"], row["start_local"], row["direction"]))
            check(
                row["coverage"] == "complete" and int(row["observed_total"]) == sum(counts.values()),
                "Exported tube count mismatch",
            )
            check(
                all(int(row["class_" + key]) == value for key, value in counts.items()),
                "Class count mismatch",
            )
        check(not expected, "Missing tube rows in delivery")
        for kind, sites in (("TMC", 6), ("OD", 2)):
            rows = list(csv.DictReader(StringIO(z.read(kind + ".csv").decode())))
            check(
                len(rows) == sites * 72 * 2
                and all(r["coverage"] == "missing" and not r["observed_total"] for r in rows),
                "Unavailable observations were filled",
            )
    with path.open("rb") as stream:
        digest = file_digest(stream, "sha256").hexdigest()
    return dict(
        filename=path.name,
        sha256=digest,
        verified_members=len(manifest["files"]),
        bytes=path.stat().st_size,
        coverage_by_direction_or_route=quality["coverage"],
        certified=False,
    )


def run(home):
    start = monotonic()
    home.mkdir(parents=True, exist_ok=False)
    plan, config = create_plan(home)
    scheduling = exercise_scheduler(home, plan, config)
    expected, missing = import_week(home, plan)
    before = check_coverage(home, plan, config, missing[0])
    receipt = survey.ingest(home, missing[0], csv_bytes([missing]), "synthetic-repair.csv")
    check(receipt["rows"] == 1 and not receipt["duplicate"], "Repair not committed")
    after = check_coverage(home, plan, config, None)
    check(atc_status(plan.storage(home))["rows"] == TUBE_CELLS, "Final cell count invalid")
    path = home / "synthetic-handover.zip"
    with survey.package(home, media=True) as output, path.open("xb") as target:
        shutil.copyfileobj(output, target)
    delivery = verify_package(path, expected)
    report = dict(
        status="passed",
        scope="Synthetic tube data and virtual scheduling only. No recorded footage.",
        start=MONDAY.isoformat(),
        days=7,
        schedule=scheduling,
        links=22,
        labels=LABELS,
        tube_cells=TUBE_CELLS,
        duplicate_uploads_ignored=22,
        overlapping_repair_rolled_back=True,
        omitted_then_repaired=dict(zip(COLUMNS, missing, strict=True)),
        complete_link_quarters_before=before,
        complete_link_quarters_after=after,
        delivery=delivery,
        elapsed_seconds=round(monotonic() - start, 3),
    )
    with (home / "summary.json").open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT / "output/hsr-weeks" / str(uuid4()),
        help="New, unused local directory",
    )
    args = parser.parse_args()
    home = args.output.absolute()
    if home.resolve() != home or str(home).startswith("\\\\") or home.exists():
        parser.error("Choose a new local directory without links or pre-existing files.")
    print("Synthetic drill folder", home, flush=True)
    print(json.dumps(run(home), indent=2))
