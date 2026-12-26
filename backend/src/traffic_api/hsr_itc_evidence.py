"""Field records, independent checks and lossless source rows for ITC survey drafts."""

from datetime import timedelta
from itertools import chain, islice

from .hsr_project import ATC_CLASSES


# Keep header and data comfortably inside Excel's 1,048,576-row limit.
MAX_RAW_ROWS = 1_000_000
VIDEO_COLUMNS = (
    "location_id", "kind", "start_local", "movement", "origin", "destination",
    "entry_local", "exit_local", "camera_id", "shift_id", "session_id", "track_id",
    "movement_index", "native_label", "native_votes", "auto", "itc_auto", "itc_reason",
    "manual", "study_class", "revision", "reviewer", "reviewer_evidence", "conflict",
    "uncertain_quarter", "epoch", "sequence",
)


def _sheets(name, columns, rows):
    source = iter(rows)
    page = 1
    while (first := next(source, None)) is not None:
        title = name if page == 1 else f"{name} {page}"
        yield title, columns, chain([first], islice(source, MAX_RAW_ROWS - 1))
        page += 1
    if page == 1:
        yield name, columns, []


def raw_tables(atc_rows, video_rows, plan):
    excluded = plan.itc.excluded()

    def tubes():
        for row in atc_rows:
            key = row["link_id"], row["start_local"], row["direction"]
            yield [*key, row["vehicle_class"], int(row["count"]), row["in_schedule"] == "True",
                   excluded.get(key)]

    def movements():
        for raw in video_rows:
            event = raw["event"]
            yield [*(event.get(k) for k in VIDEO_COLUMNS), raw["excluded_reason"]]

    yield from _sheets("Raw ATC", ["link_id", "start_local", "direction", "vehicle_class",
                                   "count", "in_schedule", "excluded_reason"], tubes())
    yield from _sheets("Raw movements", [*VIDEO_COLUMNS, "excluded_reason"], movements())


def requirements(plan):
    """Publish missing evidence without inventing project-specific acceptance values."""
    itc = plan.itc
    has_video = any(s.camera_id for s in plan.sites)
    has_atc = any(s.kind == "ATC" for s in plan.sites)
    has_od = any(s.kind == "OD" for s in plan.sites)
    yield "firm_reference", itc.firm_reference, "Record the ITC-approved survey firm reference."
    yield "police_noc", itc.police_noc, "Record the police no-objection certificate."
    yield "method_reference", itc.method_reference, "Confirm the equipment and survey method with ITC."
    yield "dates_reference", itc.dates_reference, "Confirm days, survey periods and peak windows with ITC."
    yield "layout_reference", itc.layout_reference, "Agree the reporting layout, graphics and raw data format."
    if has_od:
        yield "od_reference", itc.od_reference, "Agree the weaving routes and OD method with ITC."
    if has_atc:
        yield "counter_validation", itc.counter_validation, "Reconcile an actual counter export and calibration."
    if has_video:
        yield "video_validation", itc.video_validation, "Supply independent local track, class and route validation."
    yield "tolerances_reference", itc.tolerances_reference, "Record the agreed validation protocol and limits."
    yield "max_class_difference", itc.max_class_difference, "Enter the agreed absolute class count tolerance."
    yield "max_total_difference", itc.max_total_difference, "Enter the agreed absolute total count tolerance."
    yield "notice_reference", itc.notice_reference, "Retain the liaison engineer notification receipt."
    first = min(a for site in plan.sites for a, _ in plan.windows(site))
    timely = itc.notified_at and itc.notified_at <= first - timedelta(hours=48)
    yield "notice_time", itc.notified_at.isoformat() if timely else None, (
        "Check notice at least 48 hours before the first survey period."
    )
    mapping = plan.mapping
    if has_video and "CAR" not in mapping.video_classes:
        yield "legacy_video", None, "Legacy video classes cannot distinguish buses, vans or truck types. Recode evidence."
    detailed = set(ATC_CLASSES)
    if (has_atc and not detailed <= set(mapping.tube_classes.values())) or (
        has_video and any(mapping.video_classes.get(k) != k for k in (*ATC_CLASSES, "OTHER"))
    ) or not plan.standard_schedule:
        yield "variation_reference", itc.variation_reference, (
            "Document the agreed variation to standard classes, directions or survey week."
        )
    for name, codes in (("video", mapping.video_classes if has_video else {}),
                        ("tube", mapping.tube_classes if has_atc else {})):
        if codes and (len(set(codes.values()) - {"UNKNOWN"}) < 2 or
                      any(v.upper() == "UNKNOWN" and k.upper() != "UNKNOWN" for k, v in codes.items())):
            yield name + "_mapping", None, "Resolve collapsed or unclassified source codes before handover."


def field_rows(plan):
    log = {(r.location_id, r.day): r for r in plan.itc.field_logs}
    for site in plan.sites:
        for start, end in plan.windows(site):
            while start < end:
                stop = min(end, start.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1))
                row = log.get((site.id, start.date()))
                yield [site.id, start.isoformat(), stop.isoformat(), site.latitude, site.longitude,
                       *([row.weather, row.incidents, row.roadworks, row.supervisor, row.reference]
                         if row else [None] * 5)]
                start = stop


def _comparisons(plan, records):
    sites = {s.id: s.kind for s in plan.sites}
    itc = plan.itc
    for ref in itc.count_checks:
        key = (sites[ref.location_id], ref.location_id, ref.start_local.isoformat(), ref.movement)
        row = records.get(key)
        if row is None:
            raise ValueError("Independent count must reference a planned movement or direction")
        complete = row["coverage"] == "complete"
        unknown = row["counts"].get("UNKNOWN", 0)
        for code in [*sorted(ref.counts), None]:
            count = ref.counts[code] if code else sum(ref.counts.values())
            measured = row["counts"].get(code, 0) if code else row["observed_total"]
            tolerance = itc.max_class_difference if code else itc.max_total_difference
            difference = measured - count if complete else None
            if not complete or unknown:
                status = "incomplete" if not complete else "unknown"
            elif tolerance is None or not itc.tolerances_reference:
                status = "no agreed limit"
            else:
                status = "within limit" if abs(difference) <= tolerance else "outside limit"
            yield [*key, "class" if code else "total", code, count, measured if complete else None,
                   difference, tolerance, status, ref.reviewer, ref.reference]


def review_blockers(plan, records):
    issues = {}
    checked = {r.location_id for r in plan.itc.count_checks}
    if checked != {s.id for s in plan.sites}:
        issues["count_checks"] = "Supply independent classified count samples for every site."
    if any(r[10] != "within limit" for r in _comparisons(plan, records)):
        issues["count_differences"] = "Reconcile incomplete, unresolved or out-of-tolerance independent counts."
    return issues


def qa_tables(plan, records):
    yield "Field log", ["location_id", "start_local", "end_local", "latitude", "longitude",
                        "weather", "incidents", "roadworks", "supervisor", "record_reference"], field_rows(plan)
    yield "Survey evidence", ["check", "declared_value", "review"], (
        [name, value, msg if value is None else "Entered. Verify independently."]
        for name, value, msg in requirements(plan)
    )
    yield "ATC exclusions", ["location_id", "start_local", "direction", "reason"], (
        [*key, reason] for key, reason in sorted(plan.itc.excluded().items())
    )
    yield "Independent counts", ["kind", "location_id", "start_local", "movement_or_direction", "level",
                                 "class", "reference_count", "observed_count", "difference", "allowed_difference",
                                 "comparison", "reviewer", "evidence"], _comparisons(plan, records)
