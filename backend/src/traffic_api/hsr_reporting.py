"""Draft HSR quarter-hour returns. Observed quantities are never extrapolated."""

from __future__ import annotations

from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import tempfile

from . import hsr_atc as tubes, hsr_submission
from .hsr_atc import atc_rows, atc_status, identifier, import_atc, quarter
from .hsr_counter import export_counter
from .hsr_od import ODReport
from .hsr_package import json_bytes, package

__all__ = ["atc_rows", "atc_status", "import_atc", "build_package"]

KINDS = ("ATC", "TMC", "OD")
VIDEO = ("LV", "MV", "HV", "MC", "3W", "UNKNOWN")
STATUS = ("complete", "partial", "missing")


def _key(item):
    kind = item.get("kind")
    if kind not in KINDS:
        raise ValueError("Expected ATC, TMC or OD")
    return (
        kind,
        identifier(item.get("location_id")),
        quarter(item.get("start_local")),
        identifier(item.get("movement")),
    )


def _grid(intervals):
    grid = {}
    for item in intervals:
        key = _key(item)
        coverage = item.get("coverage", "missing")
        if key in grid or coverage not in STATUS:
            raise ValueError("Duplicate survey quarter or invalid coverage")
        if len(grid) >= 500_000:
            raise ValueError("Split schedules over 500,000 route-quarters")
        origin = identifier(item["origin"]) if item.get("origin") else ""
        destination = identifier(item["destination"]) if item.get("destination") else ""
        grid[key] = (origin, destination, coverage)
    return grid


def _mapping(config):
    if not isinstance(config, dict) or len(config) > 128:
        raise ValueError("Supply at most 128 class codes")
    mapping = {identifier(k): identifier(v) for k, v in config.items()}
    if len(mapping) != len(config) or any(
        k.upper() == "UNKNOWN" and v != "UNKNOWN" for k, v in mapping.items()
    ):
        raise ValueError("Use unique class codes and keep UNKNOWN unresolved")
    return mapping


def _events(archive, events, grid, cells, issues, od):
    with archive.member("raw/video-events.ndjson") as target:
        for item in events:
            key = _key(item)
            if key[0] == "ATC":
                raise ValueError("Use the tube importer for ATCs")
            label = identifier(item.get("study_class") or "UNKNOWN")
            reason = None
            if key not in grid:
                reason = "off_schedule_video_events"
            elif any(
                item.get(field) and value and item[field] != value
                for field, value in zip(("origin", "destination"), grid[key][:2])
            ):
                reason = "route_mismatches"
            if reason:
                issues[reason] += 1
            else:
                cells[key][label] += 1
            if key[0] == "OD":
                od.observe(key, item, reason)
            target.write(
                json.dumps({"event": item, "excluded_reason": reason}, allow_nan=False, ensure_ascii=False)
                + "\n"
            )


def _tube_snapshot(archive, home, grid, cells, issues, counter_links):
    uploads = []
    observed = set()
    profiled = set()
    with tubes.snapshot(home) as db:
        with archive.member("raw/atc.csv") as target:
            writer = csv.writer(target)
            writer.writerow([*tubes.COLUMNS, "in_schedule"])
            for row in tubes.observations(db):
                key = ("ATC", row["link_id"], row["start_local"], row["direction"])
                observed.add(row["vehicle_class"])
                if key in grid:
                    cells[key][row["vehicle_class"]] = row["count"]
                else:
                    issues["off_schedule_tube_rows"] += 1
                writer.writerow([*(row[k] for k in tubes.COLUMNS), key in grid])
        if db is not None:
            for record in db.execute("SELECT * FROM uploads ORDER BY imported_at"):
                item = dict(record)
                content = item.pop("content")
                if hashlib.sha256(content).hexdigest() != item["sha256"]:
                    raise ValueError("Tube file failed integrity check")
                item["column_map"] = json.loads(item["column_map"])
                item["path"] = "raw/tubes/" + item["sha256"] + ".csv"
                archive.space(len(content))
                archive.add(item["path"], content)
                export_counter(db, archive, item)
                if item.get("counter"):
                    counter_links.add(item["counter"]["profile"]["link_id"])
                    profiled.add(item["sha256"])
                uploads.append(item)
            if profiled:
                counter_links.difference_update({
                    link for link, digest in db.execute("SELECT DISTINCT link_id,sha256 FROM observations")
                    if digest not in profiled
                })
    archive.add("raw/tubes.json", json_bytes(uploads))
    return observed


def _aggregate(grid, cells, maps, issues):
    records = {}
    for key, (origin, destination, coverage) in grid.items():
        kind = key[0]
        raw = cells.get(key, {})
        mapping = maps["tube_classes" if kind == "ATC" else "video_classes"]
        missing = set()
        if kind == "ATC":
            missing = set(mapping) - raw.keys()
            coverage = "missing" if not raw else "partial" if missing else "complete"
        elif raw and coverage == "missing":
            coverage = "partial"
            issues["events_without_coverage"] += 1
        counts = Counter()
        for label, n in raw.items():
            if label not in mapping:
                issues["unmapped_class_rows"] += 1
            counts[mapping.get(label, "UNKNOWN")] += n
        if counts["UNKNOWN"]:
            issues["unknown_vehicles"] += counts["UNKNOWN"]
        total = sum(counts.values()) if raw or coverage == "complete" else None
        row = dict(coverage=coverage, observed_total=total, counts=counts, missing=missing, share=None)
        records[key] = row
        if kind == "OD" and (not origin or not destination):
            issues["incomplete_od_definitions"] += 1
    return records


def _tables(grid, records, maps, quality, od, plan, assessment):
    yield (
        "Read me",
        ["Project", "Value"],
        [
            ["Survey", quality["project_id"]],
            ["Status", "Provisional for review. ITC certification has not been verified."],
            ["Class reference", maps["approval_reference"] or "None supplied"],
            [
                "Local clock",
                "Dubai UTC+04. Each row covers 15 minutes from the stated time, excluding the end.",
            ],
            ["Video time", "Turning and weaving movements use the Dubai time of exit gate crossing."],
            ["Coverage units", "Counts of scheduled 15-minute intervals per direction or movement."],
            [
                "Counts",
                "A blank is unavailable. Reported zeros are explicit measurements or covered video intervals.",
            ],
            [
                "Incomplete rows",
                "Observed totals include only submitted or observed counts. No values are extrapolated.",
            ],
            ["Class gaps", "When any source code for an output class is absent the class cell stays blank."],
            [
                "OD shares",
                "Tracked shares cover completed trips only. Single exits do not demonstrate a route split.",
            ],
            ["OD matrix", "Compare tracked and reference counts separately. Blank shares have no reliable denominator."],
            ["OD comparison", "Differences are tracked minus reference. Shares differ in percentage points."],
            ["OD diagnostics", "Gate counts span tracker sessions. They can overlap and are not unique vehicle totals."],
            [
                "Evidence",
                "See raw/ for original tube CSVs and video event records, and manifest.json for file hashes.",
            ],
            *[[k, v] for k, v in quality["issues"].items()],
        ],
    )
    yield (
        "Coverage",
        ["Survey type", "Complete", "Partial", "Missing"],
        [[kind, *[quality["coverage"][kind][status] for status in STATUS]] for kind in KINDS],
    )
    yield (
        "Class map",
        ["Source", "Original class", "Reported code"],
        [[source, k, v] for source in ("tube_classes", "video_classes") for k, v in maps[source].items()],
    )
    for kind in KINDS:
        mapping = maps["tube_classes" if kind == "ATC" else "video_classes"]
        codes = sorted(set(mapping.values()) - {"UNKNOWN"}) + ["UNKNOWN"]
        columns = [
            "location_id",
            "start_local",
            "direction" if kind == "ATC" else "movement",
            "origin",
            "destination",
            "coverage",
            "observed_total",
            *["class_" + code for code in codes],
        ]
        if kind == "ATC":
            columns += ["missing_source_classes"]
        if kind == "OD":
            columns += ["origin_share_pct"]

        def rows():
            for key in sorted(k for k in grid if k[0] == kind):
                result = records[key]
                coverage = result["coverage"]
                counts = result["counts"]
                incomplete = {mapping[k] for k in result["missing"]}
                default = 0 if coverage == "complete" else None
                values = [None if c in incomplete else counts.get(c, default) for c in codes]
                remaining = []
                if kind == "ATC":
                    remaining = [", ".join(sorted(result["missing"]))]
                if kind == "OD":
                    remaining = [result["share"]]
                yield [*key[1:], *grid[key][:2], coverage, result["observed_total"], *values, *remaining]

        yield kind, columns, rows()
    yield from od.tables(records)
    if plan is not None:
        yield from hsr_submission.tables(plan, assessment, records, maps["tube_classes"])


def _workbook(archive, grid, records, maps, quality, od, plan, assessment):
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    book = Workbook(write_only=True)
    header_fill = PatternFill("solid", fgColor="123B52")
    warning = PatternFill("solid", fgColor="FFEFCA")
    for title, head, rows in _tables(grid, records, maps, quality, od, plan, assessment):
        sheet = book.create_sheet(title)
        sheet.freeze_panes = "B2"
        sheet.sheet_view.showGridLines = False
        sheet.row_dimensions[1].height = 23
        headers = []
        for i, name in enumerate(head, 1):
            width = 105 if title in ("Read me", "Submission") and i == 2 else max(len(name) + 4, 30 if i < 6 else 16)
            sheet.column_dimensions[get_column_letter(i)].width = width
            cell = WriteOnlyCell(sheet, value=name)
            cell.font = Font(b=True, color="FFFFFF")
            cell.fill = header_fill
            headers.append(cell)
        sheet.append(headers)
        with archive.member(title + ".csv") as out:
            writer = csv.writer(out)
            writer.writerow(head)
            n = 1
            for n, row in enumerate(rows, 2):
                # Treat all operator-entered text as text in both spreadsheet formats.
                row = [
                    "'" + v if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@")) else v
                    for v in row
                ]
                writer.writerow(row)
                column = 3 if title == "OD matrix" else 5
                if title in (*KINDS, "OD matrix", "OD comparison") and row[column] != "complete":
                    cell = WriteOnlyCell(sheet, value=row[column])
                    cell.fill = warning
                    row[column] = cell
                if title in ("Read me", "Submission"):
                    cell = WriteOnlyCell(sheet, value=row[1])
                    cell.alignment = Alignment(wrap_text=True, vertical="center")
                    sheet.row_dimensions[n].height = 34
                    row[1] = cell
                sheet.append(row)
        if title != "Read me":
            sheet.auto_filter.ref = f"A1:{get_column_letter(len(head))}{n}"
    with tempfile.TemporaryFile(dir=archive.home) as output:
        book.save(output)
        output.seek(0)
        archive.copy("survey.xlsx", output)


def build_package(
    home: Path,
    *,
    project_id: str,
    intervals,
    events,
    settings=None,
    raw_files=None,
    extras=None,
    plan=None,
    od_sites=(),
    od_review=(),
    video_index=None,
    reserve_gib=10,
):
    """Build a closed evidence snapshot. The caller must close the returned seekable file."""
    project_id = identifier(project_id)
    settings = settings or {}
    reference = identifier(settings["approval_reference"]) if settings.get("approval_reference") else None
    grid = _grid(intervals)
    od = ODReport(grid, od_sites, od_review)
    metadata = dict(
        project_id=project_id,
        generated_utc=datetime.now(timezone.utc).isoformat(),
        schema_version=1,
        timezone="Asia/Dubai",
        interval_minutes=15,
        video_time_basis="exit_gate",
    )

    if video_index is not None:
        if raw_files:
            raise ValueError("Conflicting video delivery modes")
        metadata["video_index"] = video_index

    def report(archive):
        issues = Counter()
        cells = defaultdict(Counter)
        _events(archive, events, grid, cells, issues, od)
        counter_links = set()
        observed = _tube_snapshot(archive, home, grid, cells, issues, counter_links)
        maps = dict(
            video_classes=_mapping(settings.get("video_classes") or {v: v for v in VIDEO}),
            tube_classes=_mapping(
                settings.get("tube_classes")
                or {v: "UNKNOWN" if v.upper() == "UNKNOWN" else v for v in sorted(observed)}
            ),
            approval_reference=reference,
        )
        if not settings.get("tube_classes") and any(k[0] == "ATC" for k in grid):
            issues["inferred_tube_classes"] += 1
        if not settings.get("video_classes") or not reference:
            issues["unverified_mapping"] += 1
        records = _aggregate(grid, cells, maps, issues)
        od_summary = od.summarize(records, issues)
        coverage = {kind: dict.fromkeys(STATUS, 0) for kind in KINDS}
        for key, row in records.items():
            coverage[key[0]][row["coverage"]] += 1
        quality = dict(
            project_id=project_id,
            status="provisional",
            certified=False,
            coverage=coverage,
            od=od_summary,
            issues=dict(issues),
            approval_reference=reference,
        )
        archive.add("class-map.json", json_bytes(maps))
        archive.add("quality.json", json_bytes(quality))
        assessment = None
        if plan is not None:
            assessment = hsr_submission.checklist(
                plan, od_sites, quality=quality, media=bool(raw_files), counter_links=counter_links
            )
            archive.add("submission-check.json", json_bytes(assessment))
        _workbook(archive, grid, records, maps, quality, od, plan, assessment)
        return quality

    return package(
        home,
        raw_files=raw_files or {},
        extras=extras or {},
        reserve_gib=reserve_gib,
        metadata=metadata,
        report=report,
    )
