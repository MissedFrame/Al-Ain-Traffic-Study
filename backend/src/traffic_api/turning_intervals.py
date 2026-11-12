"""Calendar summaries and provisional peaks from one committed atom population."""
from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from traffic_api.passage_intervals import ATOM_SECONDS, LABELS, day_bounds


def _empty(start, end, zone, routes):
    return {'start':start.isoformat(), 'end':end.isoformat(), 'local_start':start.astimezone(zone).isoformat(),
            'observed_count':0, 'by_label':dict.fromkeys(LABELS, 0),
            'routes':[{**route, 'observed_count':0, 'by_label':dict.fromkeys(LABELS, 0)} for route in routes],
            'analysed_frames':0, 'coverage':'none'}


def _add(target, source):
    target['observed_count'] += source['observed_count']
    target['analysed_frames'] += source['analysed_frames']
    for label in LABELS:
        target['by_label'][label] += source['by_label'][label]
    for result, route in zip(target['routes'], source['routes'], strict=True):
        result['observed_count'] += route['observed_count']
        for label in LABELS:
            result['by_label'][label] += route['by_label'][label]
    target['coverage'] = 'partial' if target['analysed_frames'] else 'none'


def _minute(value):
    hour, minute = map(int, value.split(':'))
    return hour * 60 + minute


def _peak(period, atoms, zone, routes, bounds, step):
    result = {'period':period, 'status':'no_candidate', 'window_start':None, 'window_end':None,
              'observed_count':None, 'routes':[], 'coverage':'none',
              'reason':'No eligible 60-minute window has observations in all four 15-minute intervals'}
    best = None
    for index in range(len(atoms) - 3):
        window = atoms[index:index + 4]
        first = datetime.fromisoformat(window[0]['start'])
        last = datetime.fromisoformat(window[-1]['end'])
        local = first.astimezone(zone)
        local_end = last.astimezone(zone)
        start_minute = local.hour * 60 + local.minute
        # Fixed-hour candidates start on local clock hours; rolling candidates on quarter hours.
        if start_minute % step or (last - first).total_seconds() != 3600:
            continue
        if bounds is not None:
            # A backward clock transition can put an interior atom outside the
            # selected wall-clock period even when both endpoints appear valid.
            if any(not bounds[0] <= (datetime.fromisoformat(atom['start']).astimezone(zone).hour * 60
                                    + datetime.fromisoformat(atom['start']).astimezone(zone).minute) < bounds[1]
                   for atom in window):
                continue
            end_minute = local_end.hour * 60 + local_end.minute
            if local_end.date() > local.date():
                end_minute += 1440
            if start_minute < bounds[0] or end_minute > bounds[1]:
                continue
        if not all(atom['analysed_frames'] > 0 for atom in window):
            continue
        candidate = _empty(first, last, zone, routes)
        for atom in window:
            _add(candidate, atom)
        if best is None or candidate['observed_count'] > best['observed_count']:
            best = candidate
    if best is not None:
        result.update(status='provisional', window_start=best['start'], window_end=best['end'],
                      observed_count=best['observed_count'], routes=best['routes'], coverage='partial', reason=None)
    return result


def build_intervals(day: date, timezone_name: str, routes: list[dict],
                    event_atoms: Iterable[tuple[int, str, str, str, str, int]] = (),
                    coverage_atoms: Iterable[tuple[int, int]] = (), *, peak_periods: dict,
                    peak_step_minutes: int) -> dict:
    """Input rows aggregate entry times; every total preserves configured route order."""
    if type(peak_step_minutes) is not int or peak_step_minutes not in (15, 60):
        raise ValueError('Peak stepping must be explicitly 15 or 60 minutes')
    zone = ZoneInfo(timezone_name)
    start, end = day_bounds(day, timezone_name)
    atoms = []
    instant = start
    while instant < end:
        following = min(end, instant + timedelta(seconds=ATOM_SECONDS))
        atoms.append(_empty(instant, following, zone, routes))
        instant = following
    route_indexes = {(row['from_approach'], row['to_approach'], row['turn']):index for index, row in enumerate(routes)}
    for index, origin, destination, turn, label, count in event_atoms:
        atom = atoms[int(index)]
        route = atom['routes'][route_indexes[(origin, destination, turn)]]
        atom['observed_count'] += int(count)
        atom['by_label'][label] += int(count)
        route['observed_count'] += int(count)
        route['by_label'][label] += int(count)
    for index, count in coverage_atoms:
        atom = atoms[int(index)]
        atom['analysed_frames'] += int(count)
        atom['coverage'] = 'partial' if atom['analysed_frames'] else 'none'
    hourly = []
    previous = None
    for atom in atoms:
        first = datetime.fromisoformat(atom['start'])
        local = first.astimezone(zone)
        key = (local.date(), local.hour, local.utcoffset())
        if key != previous:
            hourly.append(_empty(first, datetime.fromisoformat(atom['end']), zone, routes))
            previous = key
        hourly[-1]['end'] = atom['end']
        _add(hourly[-1], atom)
    daily = _empty(start, end, zone, routes)
    for atom in atoms:
        _add(daily, atom)
    peaks = {period:_peak(period, atoms, zone, routes,
                         (_minute(bounds['start']), _minute(bounds['end'])), peak_step_minutes)
             for period, bounds in peak_periods.items()}
    peaks['site'] = _peak('site', atoms, zone, routes, None, peak_step_minutes)
    return {'intervals_15m':atoms, 'hourly':hourly, 'daily':daily, 'peaks':peaks}
