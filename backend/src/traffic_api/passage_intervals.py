"""Calendar-day passage summaries built from one population of UTC atoms."""
from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, time, timedelta, timezone
import math
from zoneinfo import ZoneInfo

LABELS = ('car', 'motorcycle', 'bus', 'truck')
DIRECTIONS = ('negative_to_positive', 'positive_to_negative')
ATOM_SECONDS = 900


def day_bounds(day: date, timezone_name: str) -> tuple[datetime, datetime]:
    zone = ZoneInfo(timezone_name)
    start = datetime.combine(day, time.min, zone).astimezone(timezone.utc)
    end = datetime.combine(day + timedelta(days=1), time.min, zone).astimezone(timezone.utc)
    if end <= start:
        raise ValueError('The calendar date has no duration in this time zone')
    return start, end


def _empty(start: datetime, end: datetime, zone: ZoneInfo) -> dict:
    return {'start':start.isoformat(), 'end':end.isoformat(), 'local_start':start.astimezone(zone).isoformat(),
            'observed_count':0, 'directions':dict.fromkeys(DIRECTIONS, 0), 'by_label':dict.fromkeys(LABELS, 0),
            'analysed_frames':0, 'coverage':'none'}


def _add(target: dict, source: dict) -> None:
    target['observed_count'] += source['observed_count']
    target['analysed_frames'] += source['analysed_frames']
    for field in ('directions', 'by_label'):
        for key, count in source[field].items():
            target[field][key] += count
    target['coverage'] = 'partial' if target['analysed_frames'] else 'none'


def build_intervals(day: date, timezone_name: str,
                    event_atoms: Iterable[tuple[int, str, str, int]] = (),
                    coverage_atoms: Iterable[tuple[int, int]] = ()) -> dict:
    """Rows are SQL aggregates indexed from local midnight's UTC instant.

    Every larger interval derives from these same atoms. Offset is part of an
    hour's identity, so repeated DST hours and Lord Howe's half-hour fold remain
    distinct. Observed frames establish partial coverage only, never completeness.
    """
    zone = ZoneInfo(timezone_name)
    start, end = day_bounds(day, timezone_name)
    size = math.ceil((end - start).total_seconds() / ATOM_SECONDS)
    atoms = [_empty(start + timedelta(seconds=index * ATOM_SECONDS),
                    min(end, start + timedelta(seconds=(index + 1) * ATOM_SECONDS)), zone)
             for index in range(size)]
    for index, direction, label, count in event_atoms:
        atom = atoms[int(index)]
        atom['observed_count'] += int(count)
        atom['directions'][direction] += int(count)
        atom['by_label'][label] += int(count)
    for index, count in coverage_atoms:
        atom = atoms[int(index)]
        atom['analysed_frames'] += int(count)
        atom['coverage'] = 'partial' if atom['analysed_frames'] else 'none'
    hourly = []
    previous_key = None
    for atom in atoms:
        instant = datetime.fromisoformat(atom['start'])
        local = instant.astimezone(zone)
        key = (local.date(), local.hour, local.utcoffset())
        if key != previous_key:
            hourly.append(_empty(instant, datetime.fromisoformat(atom['end']), zone))
            previous_key = key
        hourly[-1]['end'] = atom['end']
        _add(hourly[-1], atom)
    daily = _empty(start, end, zone)
    for atom in atoms:
        _add(daily, atom)
    return {'intervals_15m':atoms, 'hourly':hourly, 'daily':daily}
