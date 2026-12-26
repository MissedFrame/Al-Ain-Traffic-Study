"""Optional calibrated speed return for a separate commissioned 24-hour survey.

Only supplied observations contribute. Every interval requires independent
coverage evidence and an expected count. The workbook always remains a draft.
"""

from collections import Counter
from contextlib import closing
import csv
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import hashlib
import math
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile

from .hsr_atc import DUBAI, identifier
from .hsr_itc_evidence import _sheets
from .hsr_itc_graphics import _anchor, style_chart

OBSERVATIONS = ("location_id", "direction", "observation_id", "observed_local", "speed_kmh")
COVERAGE = (
    "location_id", "latitude", "longitude", "direction", "start_local",
    "coverage", "expected_count", "reason", "calibration_reference",
)
WINDOWS = ((6, 12), (6, 16), (0, 24))


@dataclass
class Quarter:
    status: str | None = None
    expected: int | None = None
    reason: str = "No coverage record"
    calibration: str = ""
    speeds: Counter = field(default_factory=Counter)

    @property
    def complete(self):
        return self.status == "complete" and self.expected == self.speeds.total()

    @property
    def coverage(self):
        if self.status == "complete" and not self.complete:
            return "partial"
        return self.status or "missing"

    @property
    def exclusion(self):
        if self.status != "complete":
            return self.reason
        return "" if self.complete else "Observation count differs from coverage record"


def _csv(path, header):
    with path.open("r", encoding="utf-8-sig", newline="") as source:
        reader = csv.reader(source, strict=True)
        if next(reader, None) != list(header):
            raise ValueError(f"{path.name} requires {','.join(header)}")
        for n, row in enumerate(reader, 2):
            if len(row) != len(header):
                raise ValueError(f"{path.name} row {n} has the wrong number of columns")
            yield [v.strip() for v in row]


def _time(value):
    if not re.fullmatch(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d(?:\.\d{1,6})?)?\+04:00", value):
        raise ValueError("Use ISO survey timestamps with Dubai's +04:00 offset")
    return datetime.fromisoformat(value)


def _coverage(path):
    location = None
    grid = {}
    dates, directions = set(), set()
    for site, lat, lon, direction, stamp, state, expected, reason, calibration in _csv(path, COVERAGE):
        current = (identifier(site), float(lat), float(lon))
        if not (-90 <= current[1] <= 90 and -180 <= current[2] <= 180):
            raise ValueError("Supply valid coordinates in decimal degrees")
        if location and location != current:
            raise ValueError("Keep one location and one set of coordinates per workbook")
        location = current
        t = _time(stamp)
        key = identifier(direction), t
        if t.minute % 15 or t.second or t.microsecond or key in grid:
            raise ValueError("Coverage needs one row per direction and exact quarter hour")
        if state not in ("complete", "partial", "missing", "outage"):
            raise ValueError("Use complete, partial, missing or outage for coverage")
        if expected and not re.fullmatch(r"[0-9]{1,9}", expected):
            raise ValueError("Expected counts are nonnegative whole numbers")
        if state == "complete" and (not expected or not calibration):
            raise ValueError("Complete quarters require an expected count and calibration reference")
        if state != "complete" and not reason:
            raise ValueError("Explain every incomplete or excluded quarter")
        grid[key] = Quarter(state, int(expected) if expected else None,
                            identifier(reason) if reason else "", identifier(calibration) if calibration else "")
        dates.add(t.date())
        directions.add(direction)
    if not grid:
        raise ValueError("Supply coverage for at least one survey day")
    first = min(dates)
    n = (max(dates) - first).days + 1
    if n * len(directions) * 96 > 1_000_000:
        raise ValueError("Split the coverage register to stay within the Excel row limit")
    days = [first + timedelta(days=i) for i in range(n)]
    for direction in sorted(directions):
        for day in days:
            for i in range(96):
                grid.setdefault((direction, _slot(day, i)), Quarter())
    return location, days, sorted(directions), grid


def _slot(day, index):
    return datetime(day.year, day.month, day.day, index // 4, (index % 4) * 15, tzinfo=DUBAI)


def _observe(db, path, location, grid):
    # Retain original order and reject duplicate IDs without keeping all events in RAM.
    db.execute("""CREATE TABLE raw(direction TEXT, code TEXT, stamp TEXT, speed REAL,
               UNIQUE(direction,code))""")
    for site, direction, code, stamp, value in _csv(path, OBSERVATIONS):
        t = _time(stamp)
        key = direction, t.replace(minute=t.minute // 15 * 15, second=0, microsecond=0)
        if site != location[0] or key not in grid:
            raise ValueError("A speed observation falls outside the declared location, dates or directions")
        if not re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,6})?", value):
            raise ValueError("Use a nonnegative speed below 1000 km/h with at most six decimal places")
        speed = float(value)
        try:
            db.execute("INSERT INTO raw VALUES(?,?,?,?)", (direction, identifier(code), stamp, speed))
        except sqlite3.IntegrityError as exc:
            raise ValueError("Duplicate speed observation ID within a direction") from exc
        grid[key].speeds[speed] += 1


def _statistics(quarters, bins):
    complete = sum(q.complete for q in quarters)
    if complete < len(quarters):
        state = "missing" if all(q.coverage == "missing" for q in quarters) else "partial"
        return [state, complete, len(quarters), None, None, None, *([None] * len(bins))]
    hist = Counter()
    for quarter in quarters:
        hist.update(quarter.speeds)
    n = hist.total()
    counts = [0] * len(bins)
    mean = p85 = None
    if n:
        mean = math.fsum(v * k for v, k in hist.items()) / n
        # Linear inclusive percentile, matching the existing speed pipeline.
        rank, fraction = divmod((n - 1) * 85, 100)
        left = right = None
        cursor = 0
        for speed, count in sorted(hist.items()):
            counts[int(speed // 10)] += count
            cursor += count
            if cursor > rank and left is None:
                left = speed
            if cursor > rank + 1 and right is None:
                right = speed
        p85 = left if not fraction else left + (right - left) * fraction / 100
        mean, p85 = round(mean, 6), round(p85, 6)
    return ["complete", complete, len(quarters), n, mean, p85, *counts]


def _hourly(days, directions, grid, bins):
    for direction in directions:
        for day in days:
            for hour in range(24):
                quarters = [grid[direction, _slot(day, hour * 4 + i)] for i in range(4)]
                yield [direction, day.isoformat(), f"{hour:02}:00", *_statistics(quarters, bins)]


def _windows(days, directions, grid, bins, pooled):
    groups = (
        [("Weekday", [d for d in days if d.weekday() < 5]), ("Weekend", [d for d in days if d.weekday() >= 5])]
        if pooled else [(d.isoformat(), [d]) for d in days]
    )
    for direction in directions:
        for label, dates in groups:
            if not dates:
                continue
            for start, width in WINDOWS:
                periods = [grid[direction, _slot(day, i)] for day in dates
                           for i in range(start * 4, (start + width) * 4)]
                yield [direction, label, len(dates), f"{start:02}:00", width, *_statistics(periods, bins)]


def _sheet(book, title, header, rows, *, charts=False):
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.worksheet import Worksheet

    sheet = book.create_sheet(title)
    sheet.freeze_panes = "B2"
    sheet.sheet_view.showGridLines = False
    sheet.sheet_properties.pageSetUpPr.fitToPage = not charts
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.paperSize = Worksheet.PAPERSIZE_A3
    sheet.oddFooter.left.text = "Speed survey    /    Draft only"
    sheet.oddFooter.right.text = "Page &P of &N"
    if charts:
        sheet.page_setup.scale = 74
        sheet.column_dimensions["I"].width = 107
        sheet.sheet_view.zoomScale = 80
    else:
        sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight = 1, 0
    widths = {"Value": 104, "Field": 29, "observed_local": 36, "start_local": 30,
              "observation_id": 26, "reason": 40, "excluded_reason": 50, "calibration_reference": 30}
    cells = []
    for i, name in enumerate(header, 1):
        sheet.column_dimensions[get_column_letter(i)].width = widths.get(name, max(15, len(name) + 4))
        cell = WriteOnlyCell(sheet, value=name)
        cell.font = Font(b=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="123B52")
        cells.append(cell)
    sheet.row_dimensions[1].height = 23
    sheet.append(cells)
    n = 1
    warning = PatternFill("solid", fgColor="FFEFCA")
    for n, row in enumerate(rows, 2):
        if charts:
            sheet.row_dimensions[n].height = 18
        if title == "Survey":
            sheet.row_dimensions[n].height = 36
            value = WriteOnlyCell(sheet, value=row[1])
            value.alignment = Alignment(wrap_text=True, vertical="center")
            row[1] = value
        if "coverage" in header:
            idx = header.index("coverage")
            if row[idx] != "complete":
                cell = WriteOnlyCell(sheet, value=row[idx])
                cell.fill = warning
                row[idx] = cell
        sheet.append(row)
    if title != "Survey" and not charts:
        sheet.auto_filter.ref = f"A1:{get_column_letter(len(header))}{n}"
    return sheet


def _graphs(book, location, days, directions, rows):
    from openpyxl.chart import LineChart, Reference, Series
    from openpyxl.chart.data_source import AxDataSource, StrRef
    from openpyxl.worksheet.pagebreak import Break

    header = ["direction", "date_local", "hour", "coverage", "quarters", "samples", "mean_kmh", "p85_kmh"]
    sheet = _sheet(book, "Speed charts", header, ([*r[:5], *r[6:9]] for r in rows), charts=True)
    start = 2
    for direction in directions:
        for day in days:
            if start > 2:
                sheet.row_breaks.append(Break(id=start - 1))
            chart = LineChart()
            style_chart(chart, f"{location} / {direction} / {day.isoformat()}", "Hour of day (Dubai)", "Speed (km/h)")
            chart.x_axis.tickLblSkip = 2
            chart.legend.position = "b"
            chart.legend.overlay = False
            cat = Reference(sheet, min_col=3, min_row=start, max_row=start + 23)
            for col, color, name in ((7, "174D72", "Mean"), (8, "007C78", "85th percentile")):
                series = Series(Reference(sheet, min_col=col, min_row=start, max_row=start + 23), title=name)
                series.cat = AxDataSource(strRef=StrRef(f=str(cat)))
                series.graphicalProperties.line.solidFill = color
                series.marker.symbol, series.marker.size = "circle", 4
                series.marker.graphicalProperties.solidFill = color
                series.marker.graphicalProperties.line.solidFill = color
                series.smooth = False
                chart.series.append(series)
            sheet.add_chart(chart, _anchor(start, 687, 461))
            start += 24
    sheet.print_area = f"A1:I{start-1}"


def _workbook(db, output, location, days, directions, grid, summary, digests):
    from openpyxl import Workbook

    book = Workbook(write_only=True)
    highest = max((max(q.speeds) for q in grid.values() if q.complete and q.speeds), default=0)
    bins = list(range(0, int(highest // 10) * 10 + 1, 10))
    metrics = ["coverage", "complete_quarters", "expected_quarters", "samples", "mean_kmh", "p85_kmh",
               *(f"{n}-<{n+10}_kmh" for n in bins)]
    _sheet(book, "Survey", ["Field", "Value"], [
        ["Status", "Draft only. Confirm dates, calibration, exclusions, layout and survey acceptance with ITC."],
        ["Location", location[0]], ["Latitude", location[1]], ["Longitude", location[2]],
        ["Survey dates", f"{days[0]} through {days[-1]} inclusive. UAE time (UTC+04:00)."],
        ["Observations", summary["observations"]], ["Excluded observations", summary["excluded_observations"]],
        ["Incomplete quarters", summary["incomplete_quarters"]],
        ["Coverage", "Any incomplete quarter suppresses the whole affected summary. A complete zero has no speed."],
        ["Windows", "06:00-18:00, 06:00-22:00 and 00:00-24:00. Weekdays are Monday to Friday."],
        ["Pooled speeds", "All included individual vehicles contribute. P85 uses linear interpolation at (n-1) x 0.85."],
        ["Bins", "Each 10 km/h range includes its lower endpoint and excludes its upper endpoint."],
        ["Observations SHA-256", digests[0]], ["Coverage SHA-256", digests[1]],
    ])
    _sheet(book, "Coverage", [*COVERAGE, "observed_count", "excluded_reason", "declared_coverage"], (
        [*location, direction, stamp.isoformat(), q.coverage, q.expected, q.reason, q.calibration,
         q.speeds.total(), q.exclusion, q.status]
        for (direction, stamp), q in sorted(grid.items())
    ))
    hourly = list(_hourly(days, directions, grid, bins))
    _graphs(book, location[0], days, directions, hourly)
    _sheet(book, "Hourly", ["direction", "date_local", "start", *metrics], hourly)
    for pooled in (False, True):
        label = "day_group" if pooled else "date_local"
        _sheet(book, "Weekday weekend" if pooled else "Daily",
               ["direction", label, "days", "start", "hours", *metrics],
               _windows(days, directions, grid, bins, pooled))

    def raw():
        for direction, code, stamp, speed in db.execute("SELECT * FROM raw ORDER BY rowid"):
            t = _time(stamp)
            q = grid[direction, t.replace(minute=t.minute // 15 * 15, second=0, microsecond=0)]
            yield [location[0], direction, code, stamp, speed, q.calibration, q.exclusion]

    cols = [*OBSERVATIONS, "calibration_reference", "excluded_reason"]
    for title, head, rows in _sheets("Raw speeds", cols, raw()):
        _sheet(book, title, head, rows)
    book.save(output)


def speed_report(observations: Path, coverage: Path, output: Path):
    """Write a separate review file without changing existing studies or overwriting reports."""
    if output.suffix.lower() != ".xlsx":
        raise ValueError("Use an .xlsx output path")
    if output.exists():
        raise FileExistsError("Choose a new speed report filename")
    paths = (observations, coverage)

    def fingerprints():
        values = []
        for path in paths:
            with path.open("rb") as f:
                values.append(hashlib.file_digest(f, "sha256").hexdigest())
        return values

    digests = fingerprints()
    location, days, directions, grid = _coverage(coverage)
    with tempfile.TemporaryDirectory() as folder, closing(sqlite3.connect(Path(folder) / "raw.db")) as db:
        _observe(db, observations, location, grid)
        if fingerprints() != digests:
            raise ValueError("Source CSV changed during import")
        summary = dict(
            status="draft", certified=False, location_id=location[0], days=len(days), directions=directions,
            observations=sum(q.speeds.total() for q in grid.values()),
            excluded_observations=sum(q.speeds.total() for q in grid.values() if not q.complete),
            incomplete_quarters=sum(not q.complete for q in grid.values()),
        )
        with tempfile.TemporaryFile() as file:
            _workbook(db, file, location, days, directions, grid, summary, digests)
            file.seek(0)
            with output.open("xb") as target:
                shutil.copyfileobj(file, target)
    return summary
