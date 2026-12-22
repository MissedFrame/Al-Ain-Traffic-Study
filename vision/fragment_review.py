"""Offline, advisory heavy-vehicle continuations. Never join IDs or pool votes."""

from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from hashlib import sha256
import json
import math
from pathlib import Path

from study_classification.uvh26_matching import matching_policy


_HEAVY = {'bus', 'truck'}
_VOTING = matching_policy()
_MAX_GAP_US = 120_000
_MAX_AFTER_LINE_US = 1_000_000
_MIN_OVERLAP = .60
_MIN_PREDICTED = .80
_COMPETING = .25


def _truck_votes(record):
    """Count only independent Truck observations in the official vote ledger."""
    if (record.get('truncated') or not record.get('consistent_heavy', True)
            or record.get('audit', {}).get('competitor_veto') or record.get('method', 'baseline') != 'baseline'):
        return 0
    raw = record.get('raw_labels', {})
    votes = record.get('votes', {})
    if not raw or not votes or any(type(n) is not int or n < 1 for n in (*raw.values(), *votes.values())):
        return 0
    mapped = Counter()
    trucks = 0
    for name, count in raw.items():
        label = ''.join(c for c in name.casefold() if c.isalnum())
        mapped[_VOTING['class_map'].get(label)] += count
        if label == 'truck':
            trucks += count
    if (mapped != votes or sum(votes.values()) != record.get('independent_views')
            or max(votes.values()) != record.get('supporting_views')):
        return 0
    return trucks


def _source(record):
    numerator, denominator = _VOTING['min_agreement_fraction']
    return (record.get('study_class') == 'UNKNOWN'
            and record.get('reason') == 'conflicting_study_classes'
            and record.get('candidate_class', 'UNKNOWN') == 'UNKNOWN'
            and set(record.get('votes', {})) == {'MV', 'HV'}
            and _truck_votes(record) >= _VOTING['min_supporting_views']
            and denominator * record['supporting_views'] < numerator * record['independent_views'])


def _successor(record):
    return (record.get('study_class') == record.get('candidate_class', 'HV') == 'HV'
            and record.get('reason') == 'consistent_track_votes'
            and set(record.get('votes', {})) == {'HV'} and _truck_votes(record) > 0
            and record['supporting_views'] >= _VOTING['min_supporting_views']
            and type(record.get('support_span_us')) is int
            and record['support_span_us'] >= _VOTING['min_support_span_us']
            and record['support_span_us'] >= (record['supporting_views'] - 1) * _VOTING['min_view_separation_us'])


def _iou(a, b):
    width = min(a[2], b[2]) - max(a[0], b[0])
    height = min(a[3], b[3]) - max(a[1], b[1])
    if width <= 0 or height <= 0:
        return 0.
    common = width * height
    return common / ((a[2]-a[0])*(a[3]-a[1]) + (b[2]-b[0])*(b[3]-b[1]) - common)


@dataclass(frozen=True)
class _Point:
    us: int
    box: tuple
    neighbors: dict


@dataclass
class _Ends:
    # Retain just three real observations at either end, including boxes
    # from neighbors with no classifier record or an unconfirmed identity.
    head: list = field(default_factory=list)
    tail: deque = field(default_factory=lambda: deque(maxlen=3))
    heavy: bool = True
    confirmed_us: int | None = None

    def append(self, point, obj):
        self.heavy &= (obj['label'] in _HEAVY and obj.get('detector_label') in _HEAVY)
        if self.tail:
            previous = self.tail[-1]
            if point.us - previous.us > 250_000 or _iou(previous.box, point.box) < .35:
                self.heavy = False  # Possible earlier ID switch or interruption
        if self.confirmed_us is None and obj['confirmed'] is True:
            self.confirmed_us = point.us
        if len(self.head) < 3:
            self.head.append(point)
        self.tail.append(point)


def _read_ends(replay, session):
    ends = defaultdict(_Ends)
    ledger = sha256()
    times = {}
    with (replay / 'observations.ndjson').open('rb') as stream:
        for line in stream:
            ledger.update(line)
            frame = json.loads(line)
            if frame['type'] != 'frame':
                continue
            clock = frame['source_time']
            epoch, us = clock['epoch'], round(clock['relative_seconds'] * 1_000_000)
            if not epoch or us <= times.get(epoch, -1) or frame['session_id'] != session:
                raise ValueError('Unexpected replay clock or session')
            times[epoch] = us
            observed = [obj for obj in frame['objects'] if obj.get('observed', True)]
            boxes = {}
            for obj in observed:
                key, box = obj['track_id'], tuple(obj['box'])
                if (key in boxes or key.rpartition(':')[0] != session or len(box) != 4
                        or not (0 <= box[0] < box[2] <= 1 and 0 <= box[1] < box[3] <= 1)):
                    raise ValueError('Invalid or duplicate observed box')
                boxes[key] = box
            for obj in observed:
                key = obj['track_id']
                ends[epoch, key].append(_Point(us, boxes[key], boxes), obj)
    summary = replay / 'summary.json'
    if summary.exists() and json.loads(summary.read_bytes())['observations_sha256'] != ledger.hexdigest():
        raise ValueError('Replay observations checksum mismatch')
    return ends


def _predict(start, end, gap):
    # Extrapolate both corners, so scaling on approach is checked too.
    ratio = gap / (end.us - start.us)
    return tuple(b + (b-a)*ratio for a, b in zip(start.box, end.box))


def _movement(a, b):
    return tuple(((b.box[i]+b.box[i+2]) - (a.box[i]+a.box[i+2])) / 2 for i in (0, 1))


def _geometry(tail, head):
    a, b, c = tail
    d, e, f = head
    gap = d.us - c.us
    if not 0 < gap <= _MAX_GAP_US:
        return None
    for u, v in ((a, b), (b, c), (c, d), (d, e), (e, f)):
        if v.us-u.us > _MAX_GAP_US or _iou(u.box, v.box) < _MIN_OVERLAP:
            return None
    forward = _iou(_predict(a, c, gap), d.box)
    backward = _iou(_predict(f, d, -gap), c.box)
    if min(forward, backward) < _MIN_PREDICTED:
        return None
    # A good overlap alone also accepts stationary boxes and reversals.
    units, speeds = [], []
    for u, v in ((a, c), (c, d), (d, f)):
        dx, dy = _movement(u, v)
        length = math.hypot(dx, dy)
        if length < .002:
            return None
        units.append((dx / length, dy / length))
        speeds.append(length / (v.us - u.us))
    cosine = min(x*u + y*v for x, y in units for u, v in units)
    if cosine < .90 or max(speeds) > 2.5 * min(speeds):
        return None
    return dict(gap_us=gap, boundary_iou=_iou(c.box, d.box), forward_iou=forward,
                backward_iou=backward, motion_cosine=cosine, speed_ratio=max(speeds) / min(speeds))


def _competition(ends, epoch, source, successor):
    lhs, rhs = ends[epoch, source].tail, ends[epoch, successor].head
    first, last = lhs[-1], rhs[0]
    # An alternative may only exist inside the gap, or have poor class
    # evidence. Veto it before using the successor's class as evidence.
    peak = max((_iou(v.box, box) for v in (*lhs, *rhs) for key, box in v.neighbors.items()
                if key not in (source, successor)), default=0.)
    for (other_epoch, key), other in ends.items():
        if other_epoch != epoch or key in (source, successor):
            continue
        for point in (other.head[0], other.tail[-1]):
            if first.us-_MAX_GAP_US <= point.us <= last.us+_MAX_GAP_US:
                peak = max(peak, _iou(point.box, first.box), _iou(point.box, last.box))
    return peak


def link_fragments(replay: Path, events: list[dict], tracks: dict) -> dict[str, dict]:
    """Suggest an HV review on a single crossing using a unique non-crossing successor.

    The support and span belong only to the successor. Inputs are read-only,
    and an abstention produces no entry. No original vote or track is changed.
    """
    crossed = Counter(e['track_id'] for e in events)
    sources = {}
    for event in events:
        key, epoch = event['track_id'], event['epoch']
        record = tracks.get((epoch, key.rpartition(':')[2]), {})
        if (crossed[key] == 1 and event['last_estimate'] == 'UNKNOWN'
                and event['detector'] in _HEAVY and record.get('track_id') == key and _source(record)):
            sources[epoch, key] = event, record
    if not sources:
        return {}
    session, = {key.rpartition(':')[0] for _, key in sources}
    ends = _read_ends(replay, session)
    result = {}
    for (epoch, source), (event, record) in sources.items():
        old = ends.get((epoch, source))
        crossing = round(event['source_seconds'] * 1_000_000)
        if (not old or not old.heavy or old.confirmed_us is None or len(old.tail) < 3
                or old.confirmed_us > crossing or not 0 <= old.tail[-1].us-crossing <= _MAX_AFTER_LINE_US):
            continue
        matches = []
        for (other_epoch, key), new in ends.items():
            if (other_epoch != epoch or key in crossed or not new.heavy or len(new.head) < 3
                    or new.confirmed_us is None or new.confirmed_us > new.head[-1].us):
                continue
            audit = _geometry(old.tail, new.head)
            if audit is None:
                continue
            audit['competitor_iou'] = _competition(ends, epoch, source, key)
            if audit['competitor_iou'] >= _COMPETING:
                continue
            evidence = tracks.get((epoch, key.rpartition(':')[2]), {})
            if (evidence.get('track_id') != key or not _successor(evidence)
                    or evidence['support_span_us'] > new.tail[-1].us-new.confirmed_us):
                continue
            audit.update(source_truck_votes=_truck_votes(record), successor_truck_votes=_truck_votes(evidence),
                         source_end_us=old.tail[-1].us, successor_start_us=new.head[0].us)
            matches.append(dict(successor=key, method='fragment_link', study_class='HV',
                                reason='unique_heavy_continuation', review_only=True, audit=audit,
                                supporting_views=evidence['supporting_views'], score=evidence.get('score'),
                                independent_views=evidence['independent_views'],
                                support_span_us=evidence['support_span_us']))
        if len(matches) == 1:
            result[source] = matches[0]
    usage = Counter(m['successor'] for m in result.values())
    return {key: value for key, value in result.items() if usage[value['successor']] == 1}
