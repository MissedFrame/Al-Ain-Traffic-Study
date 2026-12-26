"""Cross-check a local HSR handover against its evidence and optional reviewer schema."""

from collections import Counter
import csv
from hashlib import sha256
from io import BytesIO, TextIOWrapper
from itertools import zip_longest
import json
from math import isclose
from xml.etree import ElementTree
from zipfile import ZipFile

from openpyxl import load_workbook
from pydantic import Field

from . import hsr_assess_sources as sources, hsr_itc_evidence, hsr_reporting, hsr_submission
from .hsr_assess_sources import require as _require
from .hsr_od import ODReport
from .hsr_project import Project, Strict


class Reference(Strict):
    """A separately supplied description of required Excel tabs, ordered headers and mappings."""
    project_id: str = Field(min_length=1)
    approval_reference: str = Field(min_length=1)
    video_classes: dict[str, str] = Field(min_length=1)
    tube_classes: dict[str, str] = Field(min_length=1)
    sheets: dict[str, list[str]] = Field(min_length=3)


def _equal(cell, value):
    if cell is None:
        return value == ""
    if isinstance(cell, bool):
        # csv.writer serializes Excel's native Boolean as exactly "True" or "False".
        return str(cell) == value
    if isinstance(cell, (float, int)):
        return isclose(cell, float(value), rel_tol=1e-14, abs_tol=1e-10)
    return cell == value


def _graphics(inner, plan, maps):
    """Require both charts per ATC direction, correct series ranges and a plan per video site."""
    directions = sum(len(s.directions) for s in plan.sites if s.kind == "ATC")
    n_classes = len(set(maps["tube_classes"].values()) | {"UNKNOWN"})
    expected = Counter()
    first = 2
    for _ in range(directions):
        for size in (24, n_classes):
            last = first + size - 1
            for col in ("E", "H"):
                span = f":${col}${last}" if first != last else ""
                expected[f"'ATC charts'!${col}${first}{span}"] += 1
            first = last + 1
    formulas, charts, pictures = Counter(), 0, 0
    for name in inner.namelist():
        if name.startswith("xl/charts/chart") and name.endswith(".xml"):
            chart = ElementTree.fromstring(inner.read(name))
            charts += 1
            for field in chart.iterfind(".//{*}f"):
                formulas[field.text] += 1
        if name.startswith("xl/drawings/drawing") and name.endswith(".xml"):
            drawing = ElementTree.fromstring(inner.read(name))
            pictures += len(drawing.findall(".//{*}pic"))
    _require(charts == 2 * directions and formulas == expected, "ATC chart missing or incorrect chart series")
    images = [p for p in inner.namelist() if p.startswith("xl/media/") and p.endswith(".png")]
    _require(pictures == len(images) == sum(bool(s.camera_id) for s in plan.sites),
             "Movement diagram inventory differs from plan")
    for path in images:
        with inner.open(path) as image:
            _require(image.read(8) == b"\x89PNG\r\n\x1a\n", "Invalid movement diagram")


def _sheets(z, plan, maps, current):
    _require(z.getinfo("survey.xlsx").file_size <= 256 * 1024**2, "Workbook too large")
    content = BytesIO(z.read("survey.xlsx"))
    with ZipFile(content) as inner:
        _require(sum(i.file_size for i in inner.infolist()) <= 1024**3, "Expanded workbook too large")
        if current:
            _graphics(inner, plan, maps)
    book = load_workbook(content, read_only=True, data_only=False, keep_links=False)
    headers, counts = {}, {}
    try:
        expected = {name[:-4] for name in z.namelist() if name.endswith(".csv") and "/" not in name}
        _require(set(book.sheetnames) == expected and len(book.sheetnames) == len(expected),
                 "Workbook and CSV inventory differ")
        for sheet in book:
            name = sheet.title
            _require(sheet.sheet_state == "visible", f"Unexpected hidden table in {name}")
            with TextIOWrapper(z.open(name + ".csv"), encoding="utf-8", newline="") as stream:
                count = -1
                for count, (cells, row) in enumerate(zip_longest(sheet.rows, csv.reader(stream, strict=True))):
                    _require(cells is not None and row is not None and len(cells) <= len(row),
                             f"Row shape mismatch in {name}")
                    if count == 0:
                        _require(all(row) and len(set(row)) == len(row), f"Invalid or duplicate header in {name}")
                        headers[name] = row
                    _require(len(row) == len(headers[name]) and all(
                        (cell is None or cell.data_type not in ("f", "e")) and _equal(cell.value if cell else None, value)
                        for cell, value in zip_longest(cells, row)
                    ), f"CSV and workbook mismatch in {name} row {count + 1}")
                _require(count >= 0, f"Missing header in {name}")
                counts[name] = count
    finally:
        book.close()
    return headers, counts


def _records(z, plan, maps, grid, segments, sites, current):
    """Derive every scheduled route-quarter from source evidence before looking at reported amounts."""
    issues = Counter()
    tubes = sources.normalized_tubes(z, grid, issues)
    if not plan.mapping.tube_classes:
        inferred = {k: "UNKNOWN" if k.upper() == "UNKNOWN" else k for row in tubes.values() for k in row}
        _require(maps["tube_classes"] == inferred, "Inferred counter classes differ from observations")
        if any(k[0] == "ATC" for k in grid):
            issues["inferred_tube_classes"] += 1
    if not plan.mapping.approval_reference:
        issues["unverified_mapping"] += 1
    excluded = plan.itc.excluded()
    if excluded:
        issues["excluded_counter_quarters"] = len(excluded)
    od = ODReport(grid, sites, plan.od_review)
    video, stats = sources.video_observations(z, grid, segments, maps, od, issues, current)
    records = {}
    for key, (_, _, state) in grid.items():
        missing = set()
        if key[0] == "ATC":
            raw = {} if key[1:] in excluded else tubes.get(key, {})
            mapping = maps["tube_classes"]
            missing = mapping.keys() - raw.keys()
            state = "missing" if not raw else "partial" if missing else "complete"
        else:
            raw = video.get(key, {})
            mapping = maps["video_classes"]
            if raw and state == "missing":
                state = "partial"
                issues["events_without_coverage"] += 1
        counts = Counter()
        for label, value in raw.items():
            if label not in mapping:
                issues["unmapped_class_rows"] += 1
            counts[mapping.get(label, "UNKNOWN")] += value
        if counts["UNKNOWN"]:
            issues["unknown_vehicles"] += counts["UNKNOWN"]
        total = sum(counts.values()) if raw or state == "complete" else None
        records[key] = dict(coverage=state, observed_total=total, counts=counts, missing=missing, share=None)
    summary = od.summarize(records, issues)
    return records, tubes, stats, od, summary, issues


def _check_sites(grid, records, sites, stats):
    """Coverage in the site register is counted once per site-quarter, before OD blind-path adjustments."""
    states = {}
    for key, (_, _, state) in grid.items():
        kind, site, stamp, _ = key
        if kind == "ATC":
            state = records[key]["coverage"]
        group = site, stamp
        states[group] = state if states.get(group, state) == state else "partial"
    counters = Counter((site, state) for (site, _), state in states.items())
    for site in sites:
        sid = site["id"]
        _require(all(site[k] == counters[sid, k] for k in hsr_reporting.STATUS)
                 and site["expected"] == sum(site[k] for k in hsr_reporting.STATUS),
                 "Site coverage differs from recording or counter evidence")
        if site["kind"] != "ATC":
            quality = site["quality"]
            _require(all(quality.get(k, 0) == stats[sid][k] for k in
                         ("unreviewed_movements", "unknown_movements", "uncertain_quarters")),
                     "Site movement diagnostics differ from reviewed events")
            _require(site["unresolved"] == sum(quality.get(k, 0) for k in (
                "pending_entries", "unmatched_entries", "unmatched_exits", "unmapped_routes", "wrong_direction"
            )), "Unresolved gate count differs from diagnostics")


def _base_counts(z, grid, records, maps, quality):
    """Check the exact shape and presence of every primary count, including partial video rows."""
    pending = set(records)
    results = {}
    for kind in hsr_reporting.KINDS:
        mapping = maps["tube_classes" if kind == "ATC" else "video_classes"]
        labels = [*sorted(set(mapping.values()) - {"UNKNOWN"}), "UNKNOWN"]
        route = "direction" if kind == "ATC" else "movement"
        expected = ["location_id", "start_local", route, "origin", "destination", "coverage",
                    "observed_total", *["class_" + v for v in labels]]
        if kind == "ATC":
            expected.append("missing_source_classes")
        if kind == "OD":
            expected.append("origin_share_pct")
        states = Counter()
        total = unknown = 0
        with TextIOWrapper(z.open(kind + ".csv"), encoding="utf-8", newline="") as stream:
            reader = csv.DictReader(stream)
            _require(reader.fieldnames == expected, f"{kind} headers differ from the required plan columns")
            for row in reader:
                key = kind, row["location_id"], row["start_local"], row[route]
                _require(key in pending and grid[key][:2] == (row["origin"], row["destination"]),
                         "Unscheduled, duplicate or mismatched route")
                pending.remove(key)
                record = records[key]
                state = record["coverage"]
                _require(row["coverage"] == state, f"{kind} coverage disagrees with observations")
                if kind == "ATC":
                    _require(row["missing_source_classes"] == ", ".join(sorted(record["missing"])),
                             "ATC missing source classes disagree with evidence")
                if kind == "OD":
                    _require(row["origin_share_pct"] == _text(record["share"]), "OD share disagrees with evidence")
                incomplete = {mapping[source] for source in record["missing"]}
                for label in labels:
                    value = record["counts"].get(label, 0 if state == "complete" else None)
                    want = None if label in incomplete else value
                    _require(row["class_" + label] == _text(want),
                             f"Class count disagrees with evidence in {kind} ({label})")
                _require(row["observed_total"] == _text(record["observed_total"]), "Total disagrees with evidence")
                states[state] += 1
                total += record["observed_total"] or 0
                unknown += record["counts"]["UNKNOWN"]
        _require(dict.fromkeys(hsr_reporting.STATUS, 0) | dict(states) == quality["coverage"][kind],
                 "Coverage totals differ")
        results[kind] = dict(rows=sum(states.values()), observed=total, unknown=unknown)
    _require(not pending, "Missing scheduled route")
    return results


def _text(value):
    """The CSV mirror uses csv.writer's lossless strings, including explicit Boolean and blank values."""
    if value is None:
        return ""
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return str(value)


def _derived(z, plan, grid, records, maps, quality, od, check, current):
    """Replay summary calculations using reconstructed cells, never values read back from the workbook."""
    # Passing plan=None requests only the common metadata and OD sheets.
    # Primary counts have already been verified directly against the reconstructed records.
    for table in hsr_reporting._tables(grid, records, maps, quality, od, None, check):
        if table[0] not in hsr_reporting.KINDS:
            yield table
    yield from hsr_submission.tables(plan, check, records, maps["tube_classes"])
    if current:
        from .hsr_itc_reports import tables as movement_tables
        yield from movement_tables(plan, grid, records, maps)
        yield from hsr_itc_evidence.qa_tables(plan, records)
        with TextIOWrapper(z.open("raw/atc.csv"), encoding="utf-8", newline="") as stream:
            movements = sources.json_rows(z, "raw/video-events.ndjson")
            yield from hsr_itc_evidence.raw_tables(csv.DictReader(stream), movements, plan)


def _check_tables(z, headers, tables, current):
    pending = set(headers) - set(hsr_reporting.KINDS)
    for name, head, rows in tables:
        _require(name in pending, f"Missing or duplicated required worksheet {name}")
        pending.remove(name)
        _require(headers[name] == list(head), f"Unexpected headers in {name}")
        with TextIOWrapper(z.open(name + ".csv"), encoding="utf-8", newline="") as stream:
            reader = csv.reader(stream, strict=True)
            next(reader)
            if name in ("Read me", "Submission", "Class map"):
                # json_bytes sorts dictionary keys. Order is irrelevant, duplicate entries are not.
                wanted = Counter(tuple(map(_text, row)) for row in rows)
                actual = Counter(map(tuple, reader))
                if not current and name in ("Read me", "Submission"):
                    # Earlier drafts used different explanatory text. Still check project status and blockers.
                    wanted = Counter({k: n for k, n in wanted.items() if k[0] not in (
                        "Time basis", "Peak periods", "Average windows", "Evidence",
                    )})
                    _require(not (wanted - actual), f"Legacy {name} differs from evidence")
                else:
                    _require(actual == wanted, f"{name} differs from evidence")
                continue
            for number, (row, expected) in enumerate(zip_longest(reader, rows), start=2):
                _require(row is not None and expected is not None and row == list(map(_text, expected)),
                         f"{name} row {number} disagrees with evidence")
    _require(not pending, f"Unexpected or unverified worksheets {sorted(pending)}")


def _reference(reference, plan, maps, headers, blockers):
    if reference is None:
        blockers["reference"] = "No reviewer specification supplied."
        return None
    if isinstance(reference, str):
        reference = reference.encode("utf-8")
    def unique(pairs):
        obj = dict(pairs)
        _require(len(obj) == len(pairs), "Duplicate key in reviewer specification")
        return obj

    ref = Reference.model_validate(json.loads(reference, object_pairs_hook=unique))
    _require({"ATC", "TMC", "OD"} <= ref.sheets.keys(), "Reference requires ATC, TMC and OD headers")
    differences = [name for name, head in ref.sheets.items() if headers.get(name) != head]
    if ref.project_id != plan.project_id or ref.approval_reference != plan.mapping.approval_reference:
        differences.append("project or approval reference")
    if ref.video_classes != maps["video_classes"] or ref.tube_classes != maps["tube_classes"]:
        differences.append("class mapping")
    missing = sorted(headers.keys() - ref.sheets.keys())
    if differences:
        blockers["reference"] = "Resolve differences from the supplied reviewer specification."
    elif missing:
        blockers["reference"] = "Supply reviewer specifications for all handover worksheets."
    return dict(sha256=sha256(reference).hexdigest(), matched=not differences,
                complete=not differences and not missing, missing_sheets=missing, differences=differences)


def assess(z, reference=None):
    """Call after verifying every member against the manifest on the same ZipFile handle."""
    manifest = json.loads(z.read("manifest.json"))
    version = manifest.get("itc_format_version", 1)
    _require(type(version) is int and version in (1, 2), "Unsupported ITC draft version")
    current = version == 2
    plan = Project.model_validate_json(z.read("handover/plan.json"))
    quality = json.loads(z.read("quality.json"))
    maps = json.loads(z.read("class-map.json"))
    check = json.loads(z.read("submission-check.json"))
    coverage = json.loads(z.read("handover/coverage.json"))
    sites = coverage["sites"]
    _require(manifest["project_id"] == quality["project_id"] == coverage["project_id"] == plan.project_id
             and manifest["quality"] == quality and manifest["interval_minutes"] == 15
             and manifest["timezone"] == "Asia/Dubai" and manifest["video_time_basis"] == "exit_gate"
             and check["certified"] is quality["certified"] is False
             and check["status"] == "draft" and quality["status"] == "provisional",
             "Invalid project identity, timing or status")
    _require(maps["video_classes"] == plan.mapping.video_classes and
             (not plan.mapping.tube_classes or plan.mapping.tube_classes == maps["tube_classes"]) and
             maps["approval_reference"] == plan.mapping.approval_reference == quality["approval_reference"],
             "Plan and class map differ")
    headers, counts = _sheets(z, plan, maps, current)
    _require(set(hsr_reporting.KINDS) <= headers.keys(), "Missing ATC, TMC or OD worksheet")
    inventory = {f["path"]: f["sha256"] for f in manifest["files"]}
    video = {k: v for k, v in inventory.items() if k.startswith("raw/video/")}
    _require(len(video) == manifest["raw_video_files"]
             and sum(z.getinfo(path).file_size for path in video) == manifest["raw_video_bytes"],
             "Raw recording inventory differs from manifest")
    _require("handover/gates.ndjson" in inventory, "Gate evidence missing")
    grid, segments = sources.planned_grid(z, plan, sites, video, current)
    records, tubes, stats, od, summary, issues = _records(z, plan, maps, grid, segments, sites, current)
    totals = _base_counts(z, grid, records, maps, quality)
    _check_sites(grid, records, sites, stats)
    counter_links = sources.reconcile_tubes(z, plan, inventory, tubes)
    _require(quality["od"] == summary and quality["issues"] == dict(issues),
             "Reported quality issues or OD totals differ from evidence")
    if current:
        calculated = hsr_submission.checklist(plan, sites, quality=quality, media=bool(video), counter_links=counter_links)
        calculated["blockers"].update(hsr_itc_evidence.review_blockers(plan, records))
        _require(check == calculated, "Submission blockers differ from evidence")
    _check_tables(z, headers, _derived(z, plan, grid, records, maps, quality, od, check, current), current)
    blockers = dict(check["blockers"])
    hsr_submission.video_checks(plan, blockers)
    blockers["authority"] = "Project-specific ITC acceptance remains external."
    if not current:
        blockers["legacy"] = "Earlier draft format. Re-export with Version 1.0.4 for all ITC checks."
    if any(s.camera_id for s in plan.sites) and not video:
        blockers["video"] = "Original video absent."
    comparison = _reference(reference, plan, maps, headers, blockers)
    return dict(status="draft", certified=False, project=plan.project_id, checked_members=len(inventory),
                workbook_rows=counts, evidence_totals=totals, raw_video_files=len(video),
                itc_format_version=version, checks_complete=current and set(blockers) == {"authority"},
                specification=comparison, blockers=blockers)
