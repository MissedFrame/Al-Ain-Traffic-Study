"""Replay original counter exports, recording coverage and reviewed video evidence for an HSR audit."""

from collections import Counter, defaultdict
from contextlib import closing
import csv
from datetime import datetime, timedelta
from io import TextIOWrapper
import json
import sqlite3
from types import SimpleNamespace

from . import hsr_atc, hsr_counter, hsr_project
from .field_movements import survey_settings
from .hsr_project import DUBAI, QUARTER, clock_windows, quarter
from .hsr_survey import coverage, routes


def require(ok, message):
    if not ok:
        raise ValueError(message)


def json_rows(z, path):
    with z.open(path) as stream:
        for line in stream:
            yield json.loads(line)


def normalized_tubes(z, grid, issues):
    """Keep explicit zero cells and off-schedule rows until the source export is reconciled."""
    cells = defaultdict(Counter)
    with TextIOWrapper(z.open("raw/atc.csv"), encoding="utf-8", newline="") as stream:
        reader = csv.reader(stream, strict=True)
        require(next(reader, None) == [*hsr_atc.COLUMNS, "in_schedule"], "Invalid normalized ATC header")
        for link, start, direction, source, count, scheduled in reader:
            key = "ATC", link, start, direction
            require(scheduled == str(key in grid), "ATC schedule flag disagrees with plan")
            require(source and count.isascii() and count.isdecimal() and len(count) <= 9,
                    "Invalid normalized ATC observation")
            require(source not in cells[key], "Duplicate normalized ATC observation")
            cells[key][source] = int(count)
            if key not in grid:
                issues["off_schedule_tube_rows"] += 1
    return cells


def _profiled(entry, data, plan, sites):
    meta = entry["counter"]
    require(meta["adapter"] == hsr_counter.ADAPTER
            and meta["metadata_sha256"] == hsr_counter._metadata_hash(meta)
            and entry["column_map"] == meta["profile"]["columns"], "Invalid equipment provenance")
    profile = hsr_counter._profile(meta["profile"])
    site = sites.get(profile.link_id)
    require(site is not None, "Unknown profiled counter link")
    profile.check(plan, site)
    rows, audit = hsr_counter._normalize(data, profile, set(plan.quarters(site)))
    audit["cells_sha256"] = hsr_counter._cell_hash(rows())
    require(meta["audit"] == audit, "Counter audit differs from original equipment CSV")
    return profile, rows()


def reconcile_tubes(z, plan, inventory, cells):
    """Consume normalized cells against each original CSV, one observation at a time."""
    sites = {s.id: s for s in plan.sites if s.kind == "ATC"}
    files, profiled, unprofiled = set(), set(), set()
    for entry in json.loads(z.read("raw/tubes.json")):
        path = entry["path"]
        require(path == f"raw/tubes/{entry['sha256']}.csv" and path not in files
                and inventory.get(path) == entry["sha256"]
                and 0 < z.getinfo(path).file_size <= hsr_atc.MAX_UPLOAD, "Missing or invalid original tube CSV")
        files.add(path)
        data = z.read(path)
        if "counter" in entry:
            profile, rows = _profiled(entry, data, plan, sites)
            profiled.add(profile.link_id)
            native = entry["counter"].get("native_path")
            if profile.native_sha256 or native:
                require(native == f"raw/tubes/{profile.native_sha256}.bin" and native not in files
                        and inventory.get(native) == profile.native_sha256, "Incorrect native counter attachment")
                files.add(native)
        else:
            mapping = entry["column_map"]
            require(set(mapping) == set(hsr_atc.COLUMNS) and len(set(mapping.values())) == len(mapping),
                    "Invalid ATC column map")
            rows = hsr_atc._records(data, mapping, None, None)
        count = 0
        for link, stamp, direction, code, value in rows:
            count += 1
            if "counter" not in entry:
                unprofiled.add(link)
            key = ("ATC", link, stamp, direction)
            require(key in cells and code in cells[key], "ATC coverage differs from original counter CSV")
            require(cells[key].pop(code) == value, "Class count differs from original counter CSV")
            if not cells[key]:
                del cells[key]
        require(count and count == entry["rows"], "Original counter CSV row count differs")
    require(not cells, "Normalized ATC rows have no original source")
    require(files == {p for p in inventory if p.startswith("raw/tubes/")}, "Unexpected counter attachment")
    return profiled - unprofiled


def _stamp(value):
    t = datetime.fromisoformat(value)
    require(t.utcoffset() == DUBAI.utcoffset(t), "Expected local Dubai timestamp")
    return t


def _identity(row):
    return row["camera_id"], row["shift_id"], row["session_id"], row["epoch"], row["sequence"]


def _video_states(site, plan, spec, details, segments, index, current):
    """Rebuild gap, overlap, lead-in and clock checks from the recorded segment intervals."""
    windows = list(clock_windows(plan, site, spec))
    if current:
        require(details["clock_windows"] == [w.evidence() for w in windows], "Clock windows differ from plan")
    travel = timedelta(seconds=spec.movement.get("max_travel_seconds", 120))
    spans, lead, sessions = defaultdict(list), defaultdict(list), defaultdict(set)
    for row in segments:
        start = _stamp(row["start_local"])
        end = start + timedelta(seconds=row["duration_seconds"])
        candidates = [w for w in windows if end > w.start - travel - timedelta(seconds=30)
                      and start < w.end + timedelta(seconds=30)]
        require(len(candidates) == 1 and end > start and row["location_id"] == site.id,
                "Invalid recorded survey segment interval")
        w = candidates[0]
        if current:
            require((row["clock_offset_ms"], row["sync_uncertainty_ms"], row["sync_checked_at"],
                     row["clock_reference"]) == (w.offset_ms, w.uncertainty_ms, w.checked_at, w.reference),
                    "Recording clock differs from plan")
        key = _identity(row)
        require(key not in index, "Duplicate recording segment")
        index[key] = site, spec, w
        left = w.start - travel
        if start < w.start and end > left:
            lead[w.start].append((max(0, (start - left).total_seconds()),
                                  min(travel.total_seconds(), (end - left).total_seconds()),
                                  row["discontinuity"] and left <= start))
        if start <= w.start and end > left:
            sessions[w.start].add(row["session_id"])
        at = max(quarter(start), w.start)
        while at < min(end, w.end):
            spans[at].append((max(0, (start - at).total_seconds()), min(900, (end - at).total_seconds()),
                              row["discontinuity"] and at <= start))
            at += QUARTER
    states = {}
    for w in windows:
        lead_ok = coverage(lead[w.start], travel.total_seconds()) == "complete" and len(sessions[w.start]) == 1
        t = w.start
        while t < w.end:
            state = coverage(spans[t])
            if state == "complete" and (not w.valid or (t == w.start and not lead_ok)):
                state = "partial"
            states[t] = state
            t += QUARTER
    return states


def planned_grid(z, plan, sites, video, current):
    """Use the plan and calibrated paths, never workbook row presence, to determine expected coverage."""
    calibration = json.loads(z.read("handover/calibration.json"))
    require(set(calibration) == {s.camera_id for s in plan.sites if s.camera_id}, "Unexpected camera calibration")
    segments, by_file, index = defaultdict(list), {}, {}
    for row in json_rows(z, "handover/segments.ndjson"):
        name = "raw/video/" + row["file"]
        require(row["camera_id"] in calibration and name not in by_file, "Unexpected or duplicate segment")
        by_file[name] = row["sha256"]
        segments[row["camera_id"]].append(row)
    require(not video or video == by_file, "Raw recording inventory differs from segment evidence")
    grid = {}
    for site, details in zip(plan.sites, sites, strict=True):
        require(all(details.get(k) == v for k, v in site.model_dump(mode="json", exclude_none=True).items()),
                "Coverage site register differs from plan")
        if site.kind == "ATC":
            paths = {d: ("", "") for d in site.directions}
            states = dict.fromkeys(plan.quarters(site), "missing")
        else:
            fields = dict(calibration_id=None, sync_checked_at=None, clock_offset_ms=None, sync_uncertainty_ms=None)
            fields.update(survey_settings(calibration[site.camera_id]))
            spec = SimpleNamespace(**fields)
            require(spec.movement["kind"] == ("weaving" if site.kind == "OD" else "turning"),
                    "Invalid movement type")
            paths = {name: pair for pair, name in routes(spec).items()}
            states = _video_states(site, plan, spec, details, segments[site.camera_id], index, current)
        require(paths and len(grid) + len(states) * len(paths) <= 500_000, "Invalid survey route grid")
        for start, state in states.items():
            for name, pair in paths.items():
                grid[site.kind, site.id, start.isoformat(), name] = (*pair, state)
    return grid, index


def _review_index(z, current):
    """Only the final revision per track is needed, but all earlier revisions must be present."""
    reviews = {}
    for row in json_rows(z, "handover/reviews.ndjson"):
        key = row["camera_id"], row["shift_id"], row["session"], row["tid"]
        revision = row["revision"]
        require(type(revision) is int and revision == reviews.get(key, (0,))[0] + 1
                and isinstance(row["reviewer"], str) and row["reviewer"].strip()
                and datetime.fromisoformat(row["saved"]).utcoffset() is not None, "Invalid review history")
        evidence = row.get("reviewer_evidence")
        if current:
            from study_classification.itc import validate_evidence
            validate_evidence(row["label"], evidence)
        reviews[key] = revision, row["label"], row["reviewer"], evidence
    return reviews


def _decision(event, reviews, mapping, current):
    key = event["camera_id"], event["shift_id"], event["session_id"], event["track_id"]
    decision = event["revision"], event["manual"], event["reviewer"], event.get("reviewer_evidence")
    require(type(event["revision"]) is int and decision == reviews.get(key, (0, None, None, None)),
            "Video decision differs from review history")
    require(event["auto"] in hsr_project.CLASSES and event["conflict"] in (0, 1),
            "Invalid automatic video decision")
    if current:
        from study_classification.itc import validate_detail
        validate_detail(event, event["auto"], event["support"])
        label = hsr_project.effective_class(event, mapping)
    else:
        label = event["manual"] or event["auto"]
    # A review outside the current scheme remains in the history. Its effective
    # label in a current export must be UNKNOWN.
    require(label == event["study_class"] and label in mapping,
            "Video class differs from reviewed evidence")
    return key


def video_observations(z, grid, segments, maps, od, issues, current):
    """Replay video decisions and any time-boundary exclusions with disk-backed identity checks."""
    reviews = _review_index(z, current)
    cells = defaultdict(Counter)
    by_site = defaultdict(Counter)
    with closing(sqlite3.connect("")) as seen:
        seen.execute("CREATE TABLE ids(camera,shift,session,track,ordinal,"
                     "PRIMARY KEY(camera,shift,session,track,ordinal)) WITHOUT ROWID")
        for item in json_rows(z, "raw/video-events.ndjson"):
            event = item["event"]
            track = _decision(event, reviews, maps["video_classes"], current)
            require(seen.execute("INSERT OR IGNORE INTO ids VALUES(?,?,?,?,?)",
                                 (*track, event["movement_index"])).rowcount, "Duplicate video movement")
            require(_identity(event) in segments, "Video event has no recording segment")
            site, spec, window = segments[_identity(event)]
            entry, exit_at = _stamp(event["entry_local"]), _stamp(event["exit_local"])
            margin = timedelta(milliseconds=window.uncertainty_ms or 0)
            uncertain = not window.valid or quarter(exit_at - margin) != quarter(exit_at + margin)
            require(event["kind"] == site.kind and event["location_id"] == site.id
                    and event["start_local"] == quarter(exit_at).isoformat()
                    and window.start - margin <= exit_at < window.end + margin
                    and entry < exit_at <= entry + timedelta(seconds=spec.movement.get("max_travel_seconds", 120))
                    and event["uncertain_quarter"] is uncertain, "Invalid video route or clock evidence")
            if current:
                require(event["sync_uncertainty_ms"] == window.uncertainty_ms
                        and event["clock_offset_ms"] == window.offset_ms
                        and event["sync_checked_at"] == window.checked_at and event["clock_reference"] == window.reference,
                        "Video clock differs from plan")
            key = site.kind, site.id, event["start_local"], event["movement"]
            reason = None
            if key not in grid:
                require(site.kind == "OD" and uncertain, "Unexpected off-schedule video event")
                reason = "off_schedule_video_events"
            else:
                require((event["origin"], event["destination"]) == grid[key][:2], "Invalid video route")
            require(item["excluded_reason"] == reason, "Video exclusion differs from plan")
            stats = by_site[site.id]
            stats["uncertain_quarters"] += int(uncertain)
            stats["unreviewed_movements"] += int(not event["revision"])
            stats["unknown_movements"] += int(event["study_class"] == "UNKNOWN")
            if reason:
                issues[reason] += 1
            else:
                cells[key][event["study_class"]] += 1
                if current and event["study_class"] == "UNKNOWN" and (event["manual"] or event["auto"]) == "3W":
                    issues["unmapped_three_wheeler_events"] += 1
                if current and site.kind == "TMC":
                    if event["conflict"] and event["manual"] in (None, "UNKNOWN"):
                        issues["tmc_unresolved_class_conflicts"] += 1
                    if uncertain:
                        issues["tmc_uncertain_quarters"] += 1
            if site.kind == "OD":
                od.observe(key, event, reason)
    return cells, by_site
