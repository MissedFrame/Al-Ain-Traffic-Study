"""HSR delivery checks and supplementary tables. Internal results never confer approval."""

from collections import defaultdict
from datetime import datetime, timedelta

from .hsr_itc_evidence import field_rows, requirements


def video_checks(plan, blocks):
    """Apply current video checks to live status and verified historical drafts.

    The original package checklist must remain reproducible when an older
    export is assessed against the version of the tables it contains.
    """
    from .tmc_itc import class_map, evidence_present, register_issues

    video = {s.id for s in plan.sites if s.camera_id}
    if not video:
        return
    blocks.update(register_issues(plan))
    if (not plan.pilot_start and plan.adr_weekend and video.intersection({"F01-TMC-1", "F01-TMC-2"})
            and not evidence_present(plan.weekend_reference)):
        blocks["adr_weekend"] = "Record the agreement for the additional ADR weekend dates."
    for name, value, message in requirements(plan):
        if name != "counter_validation" and isinstance(value, str) and not evidence_present(value):
            blocks[name] = message
    if any(row.location_id in video and not (evidence_present(row.reviewer) and evidence_present(row.reference))
           for row in plan.itc.count_checks):
        blocks["video_samples"] = "Identify the reviewer and evidence for each independent video count."
    if any(row.location_id in video and not (evidence_present(row.supervisor) and evidence_present(row.reference))
           for row in plan.itc.field_logs):
        blocks["video_logs"] = "Identify the supervisor and record for each video survey day."
    if not any(s.kind == "ATC" for s in plan.sites) and plan.mapping.approval_reference:
        # A video-only rehearsal or partial return has no counter codes.
        blocks.pop("map", None)
    if plan.mapping.approval_reference and not class_map(plan):
        blocks["video_mapping"] = "Check the detailed video class mapping, reference and any agreed grouping."


def checklist(plan, sites, *, quality=None, media=False, counter_links=()):
    """Surface outstanding requirements separately from permission to export a draft."""
    blocks = {}
    def flag(key, condition, message):
        if condition:
            blocks[key] = message

    flag("pilot", plan.pilot_start is not None, "Pilot dates are for testing only.")
    flag("scope", not plan.full_scope, "Check 22 links, directions, six turning sites, two weaving sites and survey week.")
    flag("calendar", not plan.calendar_confirmed or any(
        a.date() <= day <= (b - timedelta(microseconds=1)).date()
        for s in plan.sites for a, b in plan.windows(s) for day in plan.holidays
    ), "Verify school dates, holidays and any approved weekend work.")
    flag("map", not plan.mapping.approval_reference or not plan.mapping.tube_classes,
         "Supply the agreed class mapping and its approval reference.")
    flag("locations", any(s.latitude is None for s in plan.sites), "Supply coordinates for every site.")
    logged = {entry.location_id for entry in plan.itc.field_logs}
    flag("site_log", any(not s.field_notes and s.id not in logged for s in plan.sites),
         "Record conditions, incidents and roadworks or reference the field log at every site.")
    flag("daily_log", any(not row[-1] for row in field_rows(plan)),
         "Document weather, works, incidents and supervision on every survey day.")
    for name, value, message in requirements(plan):
        flag(name, value is None, message)
    flag("outages", bool(plan.itc.outages), "Resolve excluded equipment failures and missing quarters.")
    flag("count_checks", {r.location_id for r in plan.itc.count_checks} != {s.id for s in plan.sites},
         "Supply independent classified count samples for every site.")
    flag("coverage", any(s["complete"] != s["expected"] for s in sites),
         "Resolve partial and missing survey quarters.")
    flag("camera", any(s.get("issues") or s.get("calibrated") is False for s in sites),
         "Check site warnings, calibration, clock uncertainty and unresolved movements.")
    if quality is not None:
        issues = quality["issues"]
        flag("evidence", any(issues.values()), "Resolve the exceptions listed in the quality report.")
        flag("video", any(s.camera_id for s in plan.sites) and not media, "Include the original video.")
        flag("counter", any(s.kind == "ATC" and s.id not in counter_links for s in plan.sites),
             "Check counter source, calibration and clock evidence for every link.")
        od = quality["od"]
        flag("od_review", any(s.kind == "OD" for s in plan.sites) and (
            not od.get("origin_quarters") or od.get("reference_groups", 0) != od.get("origin_quarters")
            or od.get("disagreement_cells") or od.get("blind_paths")
        ), "Independently check weaving routes and reconcile blind or disputed paths.")
    flag("authority", True, "Verify the workbook layout and obtain project-specific ITC acceptance.")
    return dict(status="draft", certified=False, blockers=blocks)


def _sum(rows):
    return sum(row["observed_total"] for row in rows) if all(
        row and row["coverage"] == "complete" and row["observed_total"] is not None for row in rows
    ) else None


def atc_tables(records, mapping):
    """Suppress any aggregate whose comparison window is incomplete, including peak searches."""
    series = defaultdict(dict)
    for (kind, location, start, direction), row in records.items():
        if kind == "ATC":
            t = datetime.fromisoformat(start)
            series[location, direction, t.date()][t.hour * 4 + t.minute // 15] = row
    if not series:
        return
    classes = sorted(set(mapping.values()) - {"UNKNOWN"}) + ["UNKNOWN"]
    hourly, peaks, daily, averages = [], [], [], []
    groups = defaultdict(list)
    for (site, direction, day), items in sorted(series.items()):
        prefix = [site, direction, day.isoformat()]
        data = [items.get(i) for i in range(96)]
        for hour in range(24):
            rows = data[4 * hour:4 * hour + 4]
            total = _sum(rows)
            values = [sum(r["counts"].get(c, 0) for r in rows) if total is not None else None for c in classes]
            hourly.append([*prefix, f"{hour:02}:00", total, *values])
        for label, hour in (("AM", 6), ("Midday", 12), ("PM", 17)):
            rows = data[hour * 4:hour * 4 + 12]
            start = total = None
            if _sum(rows) is not None:
                totals = [_sum(rows[i:i + 4]) for i in range(9)]
                total = max(totals)
                best = hour * 4 + totals.index(total)
                start = f"{best // 4:02}:{best % 4 * 15:02}"
            peaks.append([*prefix, label, start, total])
        for length, hour in ((12, 6), (16, 6), (24, 0)):
            value = _sum(data[hour * 4:(hour + length) * 4])
            daily.append([*prefix, length, f"{hour:02}:00", value])
            for group in ("Weekday" if day.weekday() < 5 else "Weekend", "All"):
                groups[site, direction, length, group].append(value)
    for (site, direction, length, group), values in sorted(groups.items()):
        n = {"Weekday": 5, "Weekend": 2, "All": 7}[group]
        complete = sum(v is not None for v in values)
        avg = round(sum(values) / n, 3) if complete == len(values) == n else None
        averages.append([site, direction, length, group, complete, n, avg])
    base = ["location_id", "direction", "date_local"]
    yield "ATC hourly", [*base, "start", "total", *["class_" + c for c in classes]], hourly
    yield "ATC peaks", [*base, "period", "peak_start", "hour_total"], peaks
    yield "ATC daily", [*base, "hours", "start", "total"], daily
    yield "ATC averages", ["location_id", "direction", "hours", "days", "complete", "expected", "mean"], averages


def tables(plan, assessment, records, mapping):
    yield "Submission", ["Check", "Review required"], [
        ["Status", "Draft for review. No ITC approval is implied."],
        *[[k, msg] for k, msg in assessment["blockers"].items()],
        ["Time basis", "Dubai local time. An incomplete window has no total, peak or average."],
        ["Peak periods", "06–09, 12–15 and 17–20. First maximum hour at 15-minute steps."],
        ["Average windows", "Draft windows 06–18, 06–22 and 00–24. Confirm these with the reviewer."],
    ]
    yield "Site register", ["location_id", "name", "kind", "latitude", "longitude", "field_notes"], [
        [s.id, s.name, s.kind, s.latitude, s.longitude, s.field_notes] for s in plan.sites
    ]
    yield from atc_tables(records, mapping)
