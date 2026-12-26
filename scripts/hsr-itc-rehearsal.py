"""Opt-in synthetic HSR integration check. No camera, real field home or authority connection."""

import argparse
import csv
from datetime import date, datetime, timedelta
from hashlib import sha256
from io import TextIOWrapper
import json
from pathlib import Path
import runpy
import sys
import tempfile
from uuid import uuid4
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "backend/src")]

from study_classification.itc import detail
from traffic_api.field_store import FieldStore
from traffic_api.hsr_atc import project_directory
from traffic_api.hsr_counter import ingest_counter
from traffic_api.hsr_od import ODReview
from traffic_api.hsr_project import CountCheck, FieldLog, template
from traffic_api.hsr_survey import package


FIXTURE = "SYNTHETIC TEST ONLY"
WEEK = date(2027, 1, 11)
# Zero-sum variation around 28 vehicles per 15 minutes. The reverse profile lags by one hour.
PROFILE = (-6, -6, -5, -5, -4, 0, 4, 8, 5, 0, 1, 1, 3, 5, 2, 0, 0, 3, 6, 3, -1, -2, -4, -8)
BASE = dict(MC=2, CAR=14, VAN=4, BUS=2, RIGID2=3, RIGID3=2, ARTIC3PLUS=1)
PEAKS = {"AM": 7, "Midday": 13, "PM": 18}


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def counts(t, direction):
    return {**BASE, "CAR": BASE["CAR"] + PROFILE[t.hour - (direction == "reverse")]}


def create_plan(home):
    plan, config = template(WEEK)
    config.reserve_gib, config.shift_hours = 1, 4
    plan.project_id = "SYNTHETIC-ITC-104"
    plan.name = "Synthetic survey rehearsal only"
    plan.calendar_confirmed = True
    plan.mapping.approval_reference = FIXTURE + " - no ITC approval"
    # These declarations exercise the positive branch. None represent a real site or approval.
    for field in ("firm_reference", "police_noc", "method_reference", "dates_reference",
                  "layout_reference", "od_reference", "notice_reference", "counter_validation",
                  "video_validation", "tolerances_reference"):
        setattr(plan.itc, field, FIXTURE)
    plan.itc.max_class_difference = plan.itc.max_total_difference = 0
    plan.itc.notified_at = datetime.fromisoformat("2027-01-08T00:00:00+04:00")
    cameras = {c.camera_id: c for c in config.cameras}
    for index, site in enumerate(plan.sites):
        site.name = f"Synthetic site {index + 1}"
        site.field_notes, site.latitude, site.longitude = FIXTURE, 0.0, 0.0
        for day in sorted({q.date() for q in plan.quarters(site)}):
            plan.itc.field_logs.append(FieldLog(location_id=site.id, day=day, weather="Clear (simulated)",
                                               incidents="None simulated", roadworks="None simulated",
                                               supervisor=FIXTURE, reference=FIXTURE))
        first = next(plan.quarters(site))
        if site.kind == "ATC":
            sample = counts(first, "forward")
            movement = "forward"
        else:
            cam = cameras[site.camera_id]
            cam.clock_offset_ms, cam.sync_uncertainty_ms, cam.calibration_id = 0, 5, "Synthetic"
            cam.sync_checked_at = "2027-01-12T04:00:00+04:00"
            if site.kind == "OD":
                cam.movement["gates"].append(dict(name="C", line=[0.03, 0.75, 0.97, 0.75],
                                                  enter_direction="positive_to_negative"))
                cam.movement["routes"] = [dict(origin="A", destination="B", turn="Through"),
                                          dict(origin="A", destination="C", turn="Right")]
                for i, t in enumerate(plan.quarters(site)):
                    for dest in ("B", "C"):
                        plan.od_review.append(ODReview(
                            location_id=site.id, start_local=t.isoformat(), origin="A", destination=dest,
                            count=2 if dest == "B" and 1 <= i % 12 <= 4 else 1,
                            method="manual", reviewer=FIXTURE, reference=FIXTURE,
                        ))
            movement = "R001 Through"
            sample = {k: int(k == "CAR") for k in plan.mapping.video_classes if k != "UNKNOWN"}
        plan.itc.count_checks.append(CountCheck(location_id=site.id, start_local=first, movement=movement,
                                               counts=sample, reviewer=FIXTURE, reference=FIXTURE))
    (home / "hsr.json").write_text(plan.model_dump_json(), encoding="utf-8")
    (home / "cameras.json").write_text(config.model_dump_json(), encoding="utf-8")
    check(plan.full_scope and not plan.problems(config), "Invalid rehearsal plan")
    return plan, config


def import_link(home, plan, site):
    lines = ["Link,Time,Direction,Total," + ",".join(BASE)]
    for t in plan.quarters(site):
        for direction in site.directions:
            values = counts(t, direction).values()
            lines.append(",".join(map(str, [site.id, t.isoformat(), direction, sum(values), *values])))
    native = (FIXTURE + site.id).encode()
    profile = dict(
        schema_version=1, link_id=site.id, counter_model=FIXTURE, serial="SYN-" + site.id,
        operator=FIXTURE, calibration_reference=FIXTURE, clock_reference=FIXTURE, interval_minutes=15,
        time_basis="Dubai", timestamp="start", expected_total=37_632, native_sha256=sha256(native).hexdigest(),
        columns=dict(link="Link", timestamp="Time", direction="Direction", total="Total"),
        directions={d: d for d in site.directions}, classes={k: k for k in BASE},
    )
    ingest_counter(home, site.id, "\n".join(lines).encode(), "synthetic.csv", profile,
                   native=native, native_name="synthetic.raw")


def record_window(home, store, cam, stamp):
    """Supply isolated dummy bytes and tracking records. No actual video inference is exercised."""
    session, shift, epoch = (str(uuid4()) for _ in range(3))
    start = (stamp - timedelta(seconds=150)).isoformat()
    duration = 10_980
    path = home / "recordings" / cam.camera_id / epoch / "segment-000000000.mp4"
    path.parent.mkdir(parents=True)
    path.write_bytes((FIXTURE + epoch).encode())
    store.add(cam, dict(epoch=epoch, sequence=0, path=path, sha256=sha256(path.read_bytes()).hexdigest(),
                        started_at=start, duration_seconds=duration, shift_id=shift))
    movements, tracks = [], []
    for q in range(12):
        samples = [(0, "LV", "sedan"), (1, "MC", "twowheeler")]
        if 1 <= q <= 4:
            samples.append((0, "HV", "bus"))
        for n, (route, label, native) in enumerate(samples):
            at, tid = 156 + q * 900 + n * 3, len(tracks) + 1
            movements.append(dict(track_id=tid, movement_index=1, entry_elapsed_us=(at - 1) * 1_000_000,
                                  exit_elapsed_us=at * 1_000_000, study_class=label, **cam.movement["routes"][route]))
            tracks.append(dict(track_id=tid, study_class=label, first_frame=(at - 2) * 25,
                               last_frame=(at + 1) * 25, reason="supported", supporting_views=4,
                               **detail(label, 4, {native: 4})))
    result = dict(camera_id=cam.camera_id, epoch=epoch, sequence=0, session_id=session,
                  session_started_at=start, frames=duration * 25, session_frames=duration * 25,
                  tracks=len(tracks), counts={"LV": 12, "MC": 12, "HV": 4}, crossings=0, events=[],
                  movement_config=cam.movement, clock_offset_ms=0, sync_checked_at=cam.sync_checked_at,
                  sync_uncertainty_ms=5, calibration_id=cam.calibration_id, gate_events=[], movement_quality={},
                  movements=movements, tracks_detail=tracks)
    store.finish(store.next_segment(cam.camera_id), result=result)


def verify_results(z, result):
    """Use fixed expected values independent of workbook generators."""
    expected = {"ATC": (29_568, 827_904), "TMC": (864, 1008), "OD": (288, 336)}
    for kind, (rows, observed) in expected.items():
        check(result["evidence_totals"][kind] == dict(rows=rows, observed=observed, unknown=0),
              f"Incorrect {kind} totals")
    for title, size in {"Raw ATC": 206_976, "Raw movements": 1_344, "TMC junction 15": 576,
                        "TMC peaks": 48, "Independent counts": 248, "Field log": 202}.items():
        check(result["workbook_rows"][title] == size, f"Incorrect row count for {title}")
    for title in ("ATC peaks", "TMC peaks", "OD comparison"):
        with TextIOWrapper(z.open(title + ".csv"), encoding="utf-8", newline="") as stream:
            for row in csv.DictReader(stream):
                if title == "ATC peaks":
                    hour = PEAKS[row["period"]]
                    at = hour + (row["direction"] == "reverse")
                    check(row["peak_start"] == f"{at:02}:00" and int(row["hour_total"]) == 4 * (28 + PROFILE[hour]),
                          "Incorrect directional ATC peak")
                elif title == "TMC peaks":
                    hour = PEAKS[row["period"]] - 1
                    check(row["peak_start"] == f"{hour:02}:15" and row["total"] == "12"
                          and all(row["class_" + code] == "4" for code in ("MC", "BUS", "CAR")),
                          "Incorrect junction peak")
                else:
                    check(row["tracked_minus_reference"] == "0" and float(row["difference_pp"]) == 0
                          and float(row["tracked_pct"]) in (33.333333, 50, 66.666667), "Incorrect OD distribution")
    check(result["checks_complete"] and set(result["blockers"]) == {"authority"}
          and result["status"] == "draft" and not result["certified"], "Unexpected approval or missing controls")


def run(home, output):
    plan, config = create_plan(home)
    store = FieldStore(home)
    store.initialize(config)
    cameras = {c.camera_id: c for c in config.cameras}
    for site in plan.sites:
        if site.kind == "ATC":
            import_link(home, plan, site)
        else:
            for stamp, _ in plan.windows(site):
                record_window(home, store, cameras[site.camera_id], stamp)
    verify = runpy.run_path(str(ROOT / "scripts/hsr-survey.py"))["verify"]
    with package(home, media=True) as handover, ZipFile(handover) as z:
        # This deliberately matching fixture checks the comparison logic only. Never use it as a real reference.
        sheets = {}
        for name in z.namelist():
            if name.endswith(".csv") and "/" not in name:
                with z.open(name) as stream:
                    sheets[name[:-4]] = next(csv.reader([stream.readline().decode("utf-8")]))
        reference = dict(project_id=plan.project_id, **plan.mapping.model_dump(), sheets=sheets)
        result = verify(handover, assessment=True, reference=json.dumps(reference))
        verify_results(z, result)
        report = dict(
            kind="synthetic_software_rehearsal", field_evidence=False, certified=False, signed=False,
            limitations="Synthetic counts, placeholder declarations, dummy recording bytes and a self-derived "
                        "reference exercise internal logic only. No field accuracy, video decoding or ITC approval.",
            result=result,
        )
        if output:
            # Retain no device files, dummy recordings, reference JSON or submittable ZIP.
            workbook = z.read("survey.xlsx")
            report["sample_workbook_sha256"] = sha256(workbook).hexdigest()
            with (output / "SYNTHETIC-ITC-104.xlsx").open("xb") as out:
                out.write(workbook)
            with (output / "SYNTHETIC-ITC-104.json").open("x", encoding="utf-8") as out:
                json.dump(report, out, indent=2)
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Optional folder for an unsigned synthetic QA workbook and JSON")
    args = parser.parse_args()
    output = project_directory(args.output.absolute()) if args.output else None
    if output and any((output / ("SYNTHETIC-ITC-104." + ext)).exists() for ext in ("xlsx", "json")):
        parser.error("Choose an output folder without prior rehearsal files.")
    with tempfile.TemporaryDirectory(prefix="synthetic-itc-104-") as tmp:
        print(json.dumps(run(Path(tmp).resolve(), output), indent=2))


if __name__ == "__main__":
    main()
