"""Bounded live visibility advisories. No changes to counts or tracking clocks."""
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

PICTURE_SIGNALS = frozenset({'ok', 'blackout', 'whiteout', 'obstructed', 'frozen'})
_CAP = 96
_QUARTER = timedelta(minutes=15)
_MIN_US = {'blackout': 400_000, 'whiteout': 400_000, 'obstructed': 1_000_000, 'frozen': 2_000_000}


class PictureQuality:
    def __init__(self):
        self.samples = self.impaired_us = 0
        self.state = 'unknown'
        self.truncated = False
        self._rows = OrderedDict()
        self._previous = None
        self._candidate = None
        self._duration = 0
        self._pending = []

    def _record(self, begin, end, issue, duration_us):
        if issue != 'gap':
            self.impaired_us += duration_us
        # Apportion the measured source span across the host UTC quarters
        # used by the passage writer. Clock steps never imply extra coverage.
        if end <= begin or abs((end - begin).total_seconds() - duration_us / 1e6) > 1:
            begin = end - timedelta(microseconds=min(duration_us, 500_000))
        start = begin.replace(minute=begin.minute // 15 * 15, second=0, microsecond=0)
        if end - start > _QUARTER * _CAP:
            self.truncated = True
            # Jump directly to the most recent buckets on huge timestamp jumps.
            tail = end - timedelta(microseconds=1)
            start = tail.replace(minute=tail.minute // 15 * 15, second=0, microsecond=0) - _QUARTER * (_CAP-1)
        remaining = duration_us
        while start < end:
            stop = min(start + _QUARTER, end)
            key = start.isoformat()
            row = self._rows.setdefault(key, dict(issues=set(), impaired_us=0, max_gap_ms=0))
            row['issues'].add(issue)
            if issue == 'gap':
                row['max_gap_ms'] = max(row['max_gap_ms'], (duration_us + 999) // 1000)
            else:
                portion = (remaining if stop == end else
                           round(duration_us * ((stop - max(start, begin)) / (end - begin))))
                row['impaired_us'] += portion
                remaining -= portion
            if len(self._rows) > _CAP:
                self.truncated = True
                self._rows.popitem(last=False)
            start = stop

    def observe(self, frame):
        raw = frame.get('timestamp')
        if not raw:
            return
        try:
            stamp = datetime.fromisoformat(raw).astimezone(timezone.utc)
            if not 1 < stamp.year < 9999:
                return
        except (TypeError, ValueError, OverflowError):
            return
        source = frame.get('source_time') or {}
        epoch = source.get('epoch')
        seconds = source.get('relative_seconds')
        if epoch and (type(seconds) not in (float, int) or not 0 <= seconds < 2**63 / 1e6):
            return
        pts = round(seconds * 1e6) if epoch else None
        signal = frame.get('picture_signal')
        previous = self._previous
        self._previous = stamp, epoch, pts
        self.samples += int(signal is not None)
        delta = None
        if previous and previous[1] == epoch:
            if pts is not None and previous[2] is not None:
                delta = pts - previous[2]
            elif pts is None and previous[2] is None:
                delta = round((stamp - previous[0]).total_seconds() * 1e6)
        if delta is not None and delta > 500_000:
            self._record(previous[0], stamp, 'gap', delta)
        if signal != self._candidate or delta is None or not 0 < delta <= 500_000:
            self._candidate = signal
            self._duration = 0
            self._pending.clear()
            self.state = 'ok' if signal else 'unknown'
            return
        if signal not in _MIN_US:
            return
        self._duration += delta
        self._pending.append((previous[0], stamp, signal, delta))
        if self._duration >= _MIN_US[signal]:
            self.state = signal
            for span in self._pending:
                self._record(*span)
            self._pending.clear()
        elif len(self._pending) > 256:
            self._pending.clear()
            self._duration = 0

    def snapshot(self):
        return dict(state=self.state, samples=self.samples, impaired_ms=round(self.impaired_us/1000),
                    truncated=self.truncated, intervals=[
                        dict(start_utc=start, issues=sorted(row['issues']),
                             impaired_ms=round(row['impaired_us']/1000), max_gap_ms=row['max_gap_ms'])
                        for start, row in self._rows.items()])
