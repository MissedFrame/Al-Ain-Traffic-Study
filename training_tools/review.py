"""Bind blind replay review to original frames and existing verified human annotations."""
from __future__ import annotations

from collections import defaultdict
import csv
import json
import math
from pathlib import Path
from uuid import UUID

from dataset_tools.lifecycle import strict_json_object
from dataset_tools.paths import safe_file
from dataset_tools.validation import file_sha256

from .metrics import CLASS_ORDER


REVIEW_COLUMNS = ('session_id', 'source_track_id', 'source_sha256', 'frame_index',
                  'source_seconds', 'left', 'top', 'right', 'bottom',
                  'physical_vehicle_group_id', 'review_class', 'human_label_status')


def _track(value, session):
    prefix, _, key = value.rpartition(':')
    if (prefix and prefix != session) or not key.isascii() or not key.isdecimal() or int(key) <= 0:
        raise ValueError('Unexpected session or track ID')
    return int(key)


def select_views(replay: Path, clip: Path, queue: Path | None = None):
    """Select up to three separated original views per crossing track, without decoding."""
    summary = strict_json_object(safe_file(replay, 'summary.json'))
    session = summary['session']
    if str(UUID(session)) != session or summary['final_state'] != 'stopped':
        raise ValueError('Use a completed replay with a valid session identifier')
    trace = safe_file(replay, 'observations.ndjson')
    events = safe_file(replay, 'events.json')
    if (file_sha256(clip) != summary['source_sha256']
            or file_sha256(trace) != summary['observations_sha256']
            or file_sha256(events) != summary['events_sha256']):
        raise ValueError('Replay, source and events must match the original hashes')
    ids = {_track(row['track_id'], session) for row in json.loads(events.read_text(encoding='utf-8'))}
    if queue:
        selected = set()
        with queue.open(encoding='utf-8-sig', newline='') as stream:
            for row in csv.DictReader(stream):
                if row.get('session_id') != session:
                    raise ValueError('Review queue is for a different session')
                selected.add(_track(row['source_track_id'], session))
        if selected - ids:
            raise ValueError('Review queue contains tracks without crossing events')
        ids = selected
    candidates = defaultdict(list)
    last_frame = 0
    epoch = None
    with trace.open(encoding='utf-8') as stream:
        for line in stream:
            frame = json.loads(line)
            if frame['type'] != 'frame':
                continue
            source = frame['source_time']
            epoch = epoch or source['epoch']
            t = source['relative_seconds']
            width, height = frame['width'], frame['height']
            if (frame['session_id'] != session or source['epoch'] != epoch
                    or not math.isfinite(t) or t < 0 or not last_frame < frame['frame_id'] <= summary['source_frames']
                    or min(width, height) < 1 or width * height > 16_000_000):
                raise ValueError('Invalid, unordered or discontinuous replay frames')
            last_frame = frame['frame_id']
            for obj in frame['objects']:
                key = _track(obj['track_id'], session)
                if key not in ids or obj['observed'] is not True or obj['confirmed'] is not True:
                    continue
                l, top, r, bottom = obj['box']
                if not (0 <= l < r <= 1 and 0 <= top < bottom <= 1):
                    raise ValueError('Invalid normalized track box')
                box = (l * width, top * height, r * width, bottom * height)
                whole = l > 0 and top > 0 and r < 1 and bottom < 1
                rank = (whole, (r - l) * (bottom - top))
                candidates[key].append((rank, t, last_frame - 1, box, width, height))
    result = []
    for key in sorted(ids):
        chosen = []
        for _, t, index, box, width, height in sorted(candidates[key], reverse=True):
            if all(abs(t - old) >= .2 - 1e-9 for old in chosen):
                chosen.append(t)
                result.append(dict(session_id=session, source_track_id=key,
                    source_sha256=summary['source_sha256'], frame_index=index, source_seconds=t,
                    left=box[0], top=box[1], right=box[2], bottom=box[3], width=width, height=height))
                if len(chosen) == 3:
                    break
    if file_sha256(trace) != summary['observations_sha256'] or file_sha256(events) != summary['events_sha256']:
        raise ValueError('Replay changed during view selection')
    return session, ids, sorted(result, key=lambda row: row['frame_index'])


def _overlap(a, b):
    x, y, u, v = a
    i, j, k, l = b
    if not 0 <= x < u or not 0 <= y < v or not all(map(math.isfinite, a)):
        raise ValueError('Invalid review coordinates')
    intersection = max(0, min(u, k) - max(x, i)) * max(0, min(v, l) - max(y, j))
    return intersection / ((u - x) * (v - y) + (k - i) * (l - j) - intersection)


def reviewed_training_rows(plan, paths):
    """Optional allowlist. Human selections cannot add an unverified example or label."""
    if not plan['valid']:
        raise ValueError('A frozen reviewed training plan is required')
    lookup = defaultdict(list)
    for row in plan['rows_train']:
        asset = plan['assets'][row['media_asset_id']]
        lookup[asset['sha256'], row['frame_id']].append(row)
    groups = set()
    hashes = {}
    for path in paths:
        digest = file_sha256(path)
        with path.open(encoding='utf-8-sig', newline='') as stream:
            reader = csv.DictReader(stream)
            if tuple(reader.fieldnames or ()) != REVIEW_COLUMNS:
                raise ValueError('Expected the blind crop review worksheet')
            for entry in reader:
                label, status = entry['review_class'], entry['human_label_status']
                if not label or label == 'UNKNOWN':
                    continue
                if label not in CLASS_ORDER or status not in {'reviewed', 'adjudicated'}:
                    raise ValueError('Resolved selections require reviewed or adjudicated labels')
                group = entry['physical_vehicle_group_id']
                box = [float(entry[k]) for k in ('left', 'top', 'right', 'bottom')]
                matches = [r for r in lookup[entry['source_sha256'], int(entry['frame_index'])]
                           if r['physical_vehicle_group_id'] == group and r['study_class'] == label
                           and _overlap(box, r['bbox_xyxy_pixels']) >= .5]
                if not matches:
                    raise ValueError('Human selection does not match a verified training crop')
                groups.add(group)
        if digest != file_sha256(path):
            raise ValueError('Review changed during selection')
        hashes[path.resolve()] = digest
    rows = [row for row in plan['rows_train'] if row['physical_vehicle_group_id'] in groups]
    if {row['study_class'] for row in rows} != set(CLASS_ORDER):
        raise ValueError('Reviewed training selections must cover all four classes')
    return rows, hashes
