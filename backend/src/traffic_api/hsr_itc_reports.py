"""Supplementary HSR returns computed from the audited 15-minute route grid.

Every video site, including a weaving site, appears once in each applicable
table. A junction peak is one common interval for all its approaches and
movements. Counts are never extrapolated from incomplete coverage.
"""

from collections import defaultdict
from datetime import datetime, timedelta

from .hsr_itc_graphics import add_graphics, configure_sheet

__all__ = ["tables", "add_graphics", "configure_sheet"]

# Three-hour survey windows in Dubai time. No peak search spans a recording gap.
PERIODS = (("AM", 6), ("Midday", 12), ("PM", 17))


def _classes(mapping):
    return [*sorted(set(mapping.values()) - {"UNKNOWN"}), "UNKNOWN"]


def _coverage(rows):
    if not rows or all(not r or r["coverage"] == "missing" for r in rows):
        return "missing"
    if all(r and r["coverage"] == "complete" and r["observed_total"] is not None for r in rows):
        return "complete"
    return "partial"


def _totals(rows, classes):
    state = _coverage(rows)
    if state != "complete":
        return [state, None, *([None] * len(classes))]
    return [
        state,
        sum(r["observed_total"] for r in rows),
        *(sum(r["counts"].get(c, 0) for r in rows) for c in classes),
    ]


def _clock(index):
    return f"{index // 4:02}:{index % 4 * 15:02}"


def _video_index(grid, records):
    """Key the same route by entry, stable movement ID and exit across days."""
    sites = defaultdict(lambda: defaultdict(dict))
    for key, route in grid.items():
        kind, site, stamp, movement = key
        if kind not in ("TMC", "OD"):
            continue
        at = datetime.fromisoformat(stamp)
        index = at.hour * 4 + at.minute // 15
        path = (route[0], movement, route[1])
        sites[site, kind][at.date().isoformat()][index, path] = records.get(key)
    return sites


def _grouping(paths):
    approaches = defaultdict(list)
    for path in paths:
        approaches[path[0]].append(path)
    return {
        "junction": [((), paths)],
        "approach": [((origin,), routes) for origin, routes in approaches.items()],
        "movement": [(path, [path]) for path in paths],
    }


def _observations(day, paths, start, width):
    return [day.get((slot, path)) for slot in range(start, start + width) for path in paths]


def _peak(day, paths, hour):
    """Require all twelve quarters on all routes, even outside the winning hour."""
    first = hour * 4
    window = _observations(day, paths, first, 12)
    state = _coverage(window)
    if state != "complete":
        return state, None
    volumes = [sum(day[i, path]["observed_total"] for path in paths) for i in range(first, first + 12)]
    # max returns the first maximum, including a fully observed zero-volume window.
    return state, first + max(range(9), key=lambda i: sum(volumes[i:i + 4]))


def _video_tables(sites, classes):
    fields = {
        "junction": [],
        "approach": ["origin"],
        "movement": ["origin", "movement", "destination"],
    }
    details = []
    for (site, kind), days in sorted(sites.items()):
        paths = sorted({path for day in days.values() for _, path in day})
        groups = _grouping(paths)
        for date, day in sorted(days.items()):
            slots = sorted({i for i, _ in day})
            hours = sorted({i // 4 * 4 for i in slots})
            peaks = [(label, *_peak(day, paths, hour)) for label, hour in PERIODS]
            details.append(([site, kind, date], day, groups, slots, hours, peaks))

    def rows(level, period):
        for prefix, day, groups, slots, hours, peaks in details:
            if period == "peak":
                for label, state, start in peaks:
                    for key, paths in groups[level]:
                        if start is None:
                            # Even complete approaches have no selected hour if the junction search failed.
                            yield [*prefix, label, None, *key, state, None, *([None] * len(classes))]
                        else:
                            values = _totals(_observations(day, paths, start, 4), classes)
                            yield [*prefix, label, _clock(start), *key, *values]
            else:
                width = 1 if period == "quarter" else 4
                for start in slots if width == 1 else hours:
                    for key, paths in groups[level]:
                        values = _totals(_observations(day, paths, start, width), classes)
                        yield [*prefix, _clock(start), *key, *values]

    for title, level, period in (
        ("TMC approach 15", "approach", "quarter"),
        ("TMC junction 15", "junction", "quarter"),
        ("TMC movement hourly", "movement", "hour"),
        ("TMC approach hourly", "approach", "hour"),
        ("TMC junction hourly", "junction", "hour"),
        ("TMC peaks", "junction", "peak"),
        ("TMC peak approaches", "approach", "peak"),
        ("TMC peak movements", "movement", "peak"),
    ):
        interval = ["period", "peak_start"] if period == "peak" else ["start"]
        head = [
            "location_id", "kind", "date_local", *interval, *fields[level], "coverage", "total",
            *["class_" + c for c in classes],
        ]
        yield title, head, rows(level, period)


def _chart_rows(plan, grid, records, classes):
    """One profile and one volume-by-class series per direction. Gaps stay blank."""
    groups = defaultdict(dict)
    for key in grid:
        kind, site, stamp, direction = key
        if kind != "ATC":
            continue
        t = datetime.fromisoformat(stamp)
        slot = t.hour * 4 + t.minute // 15
        groups[site, direction][t.date(), slot] = records.get(key)
    dates = [plan.atc_start + timedelta(days=i) for i in range(7)]
    for (site, direction), series in sorted(groups.items()):
        prefix = [site, direction, dates[0].isoformat()]
        week = [[series.get((date, i)) for i in range(96)] for date in dates]
        for hour in range(24):
            quarters = [day[4 * hour:4 * hour + 4] for day in week]
            n = sum(_coverage(q) == "complete" for q in quarters)
            rows = [r for q in quarters for r in q]
            value = round(sum(r["observed_total"] for r in rows) / 7, 3) if n == 7 else None
            yield [*prefix, "Hourly mean", _clock(hour * 4), _coverage(rows), n, value]
        n = sum(_coverage(day) == "complete" for day in week)
        rows = [r for day in week for r in day]
        state = _coverage(rows)
        for code in classes:
            value = sum(r["counts"].get(code, 0) for r in rows) if n == 7 else None
            yield [*prefix, "Week by class", code, state, n, value]


def tables(plan, grid, records, maps):
    """Yield sheet titles, headings and the exact rows used for the CSV mirrors."""
    sites = _video_index(grid, records)
    if sites:
        from .hsr_itc_graphics import movement_rows

        yield (
            "Movement plan",
            ["location_id", "kind", "dates_local", "entry_id", "origin", "movement", "exit_id", "destination"],
            movement_rows(grid),
        )
        yield from _video_tables(sites, _classes(maps["video_classes"]))
    if any(key[0] == "ATC" for key in grid):
        yield (
            "ATC charts",
            ["location_id", "direction", "week_start", "measure", "label", "coverage", "complete_days", "vehicles"],
            _chart_rows(plan, grid, records, _classes(maps["tube_classes"])),
        )
