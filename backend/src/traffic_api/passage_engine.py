"""CPU-only, serializable finite-line passage detection. No media or DB imports.

The anchor is the observed box's bottom centre. Two stable sides separated by
an actually observed finite-segment crossing create a passage. Tracking errors
are not resolved here; different source IDs are never heuristically merged.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import math
from uuid import UUID
from zoneinfo import ZoneInfo


VEHICLE_LABELS = ('car', 'motorcycle', 'bus', 'truck')
MAX_LINES = 8
_EPS = 1e-10
_FIELDS = {'algorithm', 'anchor', 'start', 'end', 'deadband', 'stable_observations',
           'max_gap_seconds', 'timezone_name', 'positive_label', 'negative_label',
           'eligible_labels', 'repeat_policy'}


def _number(value, minimum, maximum):
    if type(value) not in (int, float) or not math.isfinite(value) or not minimum <= value <= maximum:
        raise ValueError('Counting geometry/settings must use bounded finite numbers')
    return float(value)


def _point(value):
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError('A counting point must have two normalized coordinates')
    return [_number(v, 0, 1) for v in value]


def _label(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 80 or any(ord(c) < 32 for c in value):
        raise ValueError('A direction label must be a short nonempty plain-text label')
    return value.strip()


def validate_config(value: dict) -> dict:
    if not isinstance(value, dict) or set(value) != _FIELDS:
        raise ValueError('Counting configuration fields do not match the supported contract')
    if (value['algorithm'] != 'line_crossing_v1' or value['anchor'] != 'bottom_center'
            or value['repeat_policy'] not in ('every_stable_crossing', 'clear_before_return')
            or value['eligible_labels'] != list(VEHICLE_LABELS)):
        raise ValueError('Unsupported counting policy')
    start, end = _point(value['start']), _point(value['end'])
    if math.dist(start, end) < .01:
        raise ValueError('Counting line must span at least 1% of the normalized image')
    stable = value['stable_observations']
    if type(stable) is not int or not 2 <= stable <= 10:
        raise ValueError('Counting stability must be 2 to 10 observations')
    zone = value['timezone_name']
    if not isinstance(zone, str) or len(zone) > 64:
        raise ValueError('Invalid counting time zone')
    try:
        ZoneInfo(zone)
    except (ValueError, KeyError) as error:
        raise ValueError('Invalid counting time zone') from error
    return {**value, 'start':start, 'end':end,
            'deadband':_number(value['deadband'], .0001, .1),
            'max_gap_seconds':_number(value['max_gap_seconds'], .05, 5),
            'positive_label':_label(value['positive_label']), 'negative_label':_label(value['negative_label'])}


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                    allow_nan=False).encode('utf-8')).hexdigest()


def config_sha256(value: dict) -> str:
    return _digest(validate_config(value))


def validate_context(value: dict) -> dict:
    if not isinstance(value, dict) or set(value) != {'version', 'lines'} or type(value['version']) is not int or value['version'] != 1:
        raise ValueError('Unsupported counting capture context')
    lines = value['lines']
    if not isinstance(lines, list) or len(lines) > MAX_LINES:
        raise ValueError('At most eight counting lines can be bound to a capture')
    result = []
    seen = set()
    for line in lines:
        if not isinstance(line, dict) or set(line) != {'id', 'config', 'config_sha256'}:
            raise ValueError('Invalid counting line snapshot')
        identity = str(UUID(line['id']))
        if identity in seen:
            raise ValueError('Counting line snapshots must be unique')
        seen.add(identity)
        config = validate_config(line['config'])
        if config_sha256(config) != line['config_sha256']:
            raise ValueError('Counting line snapshot digest does not match')
        result.append({'id':identity, 'config':config, 'config_sha256':line['config_sha256']})
    return {'version':1, 'lines':sorted(result, key=lambda row:row['id'])}


def context_sha256(value):
    return _digest(validate_context(value))


def _instant(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError('Counting requires an aware event timestamp')
    return value.astimezone(timezone.utc)


def _stamp(value):
    return value.isoformat().replace('+00:00', 'Z')


def quarter_start(timestamp, zone):
    local = _instant(timestamp).astimezone(ZoneInfo(zone))
    return local.replace(minute=local.minute//15*15, second=0, microsecond=0).astimezone(timezone.utc)


def _distance(config, point):
    a, b = config['start'], config['end']
    dx, dy = b[0]-a[0], b[1]-a[1]
    return (dx*(point[1]-a[1])-dy*(point[0]-a[0])) / math.hypot(dx, dy)


def _side(distance):
    return 1 if distance > _EPS else -1 if distance < -_EPS else 0


def _clearance(config, width, height):
    """Distance along the line normal, scaled to the observed vehicle."""
    a, b = config['start'], config['end']
    dx, dy = abs(b[0]-a[0]), abs(b[1]-a[1])
    extent = (dy*width + dx*height) / math.hypot(dx, dy)
    return max(2*config['deadband'], .35*extent)


def _discontinuous_return(config, state, frame_id, point, distance, width, height):
    """Don't interpolate a reverse crossing through a likely change of vehicle."""
    if frame_id - state['last_frame'] < 3 or state.get('await_clear'):
        return False
    history = state.get('recent_distances', ())
    if len(history) != 3 or distance * history[-1] >= 0:
        return False
    # The last three observations moved steadily away on one side. A
    # straight return or continuous visible turn still counts normally.
    sign = _side(history[-1])
    a, b, c = (d * sign for d in history)
    if not (config['deadband'] < a < b < c and c - a > config['deadband']):
        return False
    if abs(distance - history[-1]) <= _clearance(config, width, height):
        return False
    p, q = config['start'], config['end']
    dx, dy = q[0]-p[0], q[1]-p[1]
    x, y = state['last_point']
    lateral = abs((point[0]-x)*dx + (point[1]-y)*dy) / math.hypot(dx, dy)
    return lateral > _clearance(config, height, width)


def _intersection(config, before, after):
    """Return travel fraction only if BOTH finite segments intersect."""
    a, b = config['start'], config['end']
    rx, ry = after[0]-before[0], after[1]-before[1]
    sx, sy = b[0]-a[0], b[1]-a[1]
    determinant = rx*sy-ry*sx
    if abs(determinant) <= _EPS:
        return None
    qx, qy = a[0]-before[0], a[1]-before[1]
    t, u = (qx*sy-qy*sx)/determinant, (qx*ry-qy*rx)/determinant
    if -_EPS <= t <= 1+_EPS and -_EPS <= u <= 1+_EPS:
        return min(1., max(0., t))
    return None


def _on_segment(config, point):
    a, b = config['start'], config['end']
    length_squared = (b[0]-a[0])**2+(b[1]-a[1])**2
    u = ((point[0]-a[0])*(b[0]-a[0])+(point[1]-a[1])*(b[1]-a[1]))/length_squared
    return -_EPS <= u <= 1+_EPS


def advance(config: dict, state: dict | None, *, box: list, frame_id: int,
            timestamp: datetime | str, confirmed: bool) -> tuple[dict, list[dict]]:
    """One observed anchor in, new state and newly confirmed passages out.

    State is transaction-owned JSON. Callers must persist state and returned
    events atomically; retries with the same input state return identical data.
    No crossing is inferred across a time gap exceeding the configured limit.
    """
    config = validate_config(config)
    return _advance_validated(config,state,box=box,frame_id=frame_id,timestamp=timestamp,confirmed=confirmed)


def _advance_validated(config, state, *, box, frame_id, timestamp, confirmed, copy_state=True):
    """Internal core for a prevalidated pinned gate; caller may own its state.

    Public advance still validates each caller-supplied configuration. Turning
    preparation validates gates once and already copies its entire owned state.
    """
    if type(frame_id) is not int or frame_id < 0 or type(confirmed) is not bool:
        raise ValueError('Invalid counting frame/confirmation metadata')
    if not isinstance(box, (list, tuple)) or len(box) != 4:
        raise ValueError('Counting requires a normalized vehicle box')
    x1, y1, x2, y2 = [_number(v, 0, 1) for v in box]
    if x2 <= x1 or y2 <= y1:
        raise ValueError('Counting box must have positive extent')
    now = _instant(timestamp)
    point = [(x1+x2)/2, y2]
    state = (deepcopy(state) if copy_state else state) if state else {'version':1, 'ordinal':0, 'pending':[]}
    if state.get('version') != 1:
        raise ValueError('Unsupported counting state')
    if 'last_frame' in state and frame_id <= state['last_frame']:
        raise ValueError('Counting frame IDs must strictly increase')
    reset = 'last_at' not in state
    if not reset:
        gap = (now-_instant(state['last_at'])).total_seconds()
        reset = gap <= 0 or gap > config['max_gap_seconds']
        if gap < 0:
            state['pending'] = []  # Do not release future-dated evidence after clock rollback.
    distance = _distance(config, point)
    protected = config['repeat_policy'] == 'clear_before_return'
    if protected and not reset:
        reset = _discontinuous_return(config, state, frame_id, point, distance, x2-x1, y2-y1)
    if reset:
        ordinal, pending = state['ordinal'], state['pending']
        state = {'version':1, 'ordinal':ordinal, 'pending':pending,
                 'stable_side':0, 'candidate_side':0, 'streak':0,
                 'edge':None, 'nonzero':None, 'contact':None}
    if protected:
        state['recent_distances'] = [*state.get('recent_distances', ())[-2:], distance]
    raw_side = _side(distance)
    previous = state.get('nonzero')
    if raw_side == 0:
        state['contact'] = {'point':point, 'at':_stamp(now), 'frame':frame_id}
    else:
        if previous and previous['side'] != raw_side:
            contact = state.get('contact')
            if contact:
                fraction = 0. if _on_segment(config, contact['point']) else None
                before_at, before_frame = _instant(contact['at']), contact['frame']
            else:
                fraction = _intersection(config, previous['point'], point)
                before_at, before_frame = _instant(previous['at']), previous['frame']
            if fraction is not None and previous['side'] == state['stable_side']:
                crossed = before_at + (now-before_at)*fraction
                state['edge'] = {'from_side':previous['side'], 'to_side':raw_side,
                    'crossed_at':_stamp(crossed), 'frame_before':before_frame, 'frame_after':frame_id}
            elif raw_side == state['stable_side']:
                state['edge'] = None
        state['nonzero'] = {'point':point, 'at':_stamp(now), 'frame':frame_id, 'side':raw_side}
        state['contact'] = None
    band_side = _side(distance) if abs(distance) > config['deadband']+_EPS else 0
    if protected:
        # Keep first-passage timing unchanged. Count the clearance streak even
        # while confirming a transition, so a fast genuine return is possible.
        clear = band_side if abs(distance) > _clearance(config, x2-x1, y2-y1) else 0
        state['clear_hits'] = (state.get('clear_hits', 0)+1 if clear and state.get('clear_side') == clear
                               else int(bool(clear)))
        state['clear_hits'] = min(state['clear_hits'], config['stable_observations'])
        state['clear_side'] = clear
        if state.get('await_clear'):
            # Oscillation must not advance the stable side or leave a latent
            # edge. Only sustained travel into the destination rearms this ID.
            state['edge'] = None
            if clear == state['stable_side'] and state['clear_hits'] >= config['stable_observations']:
                state['await_clear'] = False
            band_side = 0
    if band_side and band_side != state['stable_side']:
        state['streak'] = state['streak']+1 if state['candidate_side'] == band_side else 1
        state['candidate_side'] = band_side
        if state['streak'] >= config['stable_observations']:
            edge = state['edge']
            if state['stable_side'] and edge and edge['from_side'] == state['stable_side'] and edge['to_side'] == band_side:
                if protected:
                    state['await_clear'] = state['clear_hits'] < config['stable_observations']
                state['ordinal'] += 1
                state['pending'].append({'crossing_index':state['ordinal'],
                    'direction':'negative_to_positive' if band_side > 0 else 'positive_to_negative',
                    **{key:edge[key] for key in ('crossed_at','frame_before','frame_after')}})
                if len(state['pending']) > 64:
                    raise ValueError('Unconfirmed crossing buffer exceeded its bounded capacity')
            state['stable_side'] = band_side
            state['candidate_side'], state['streak'], state['edge'] = 0, 0, None
    else:
        state['candidate_side'], state['streak'] = 0, 0
    state.update(last_frame=frame_id, last_at=_stamp(now), last_point=point)
    events = state['pending'] if confirmed else []
    if confirmed:
        state['pending'] = []
    return state, events
