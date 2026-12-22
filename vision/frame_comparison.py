"""Compare native source frames and UVH sampling clocks across paced replays."""

from hashlib import sha256
import json
import math
from pathlib import Path

from study_classification.recording_visual_classification import MOTOR_LABELS


def _eligible(objects, session):
    # Mirror LiveUVH.submit_frame before the first eligible sample in a bin.
    for obj in objects:
        if (obj.get('observed') is not True or obj.get('confirmed') is not True
                or obj['label'] not in MOTOR_LABELS
                or obj['track_id'].rpartition(':')[0] != session):
            continue
        x1, y1, x2, y2 = obj['box']
        if x1 < x2 and y1 < y2:
            return True
    return False


def _ledger(summary, live, *, production):
    session, metrics = summary['session'], summary['metrics']
    digest = sha256()
    frames, first = {}, {}
    hz = metrics['hz']
    previous_id, previous_seconds, previous_pts = 0, -1, None
    clock = None
    with (live / session / 'observations.ndjson').open('rb') as stream:
        for line in stream:
            digest.update(line)
            frame = json.loads(line)
            if frame['session_id'] != session:
                raise ValueError('Cross-session replay observations')
            if frame['type'] != 'frame':
                continue
            fid, source = frame['frame_id'], frame['source_time']
            seconds, pts = source['relative_seconds'], source['pts']
            current = source['epoch'], source['time_base_num'], source['time_base_den']
            if (type(fid) is not int or fid <= previous_id or type(pts) is not int
                    or type(seconds) not in (int, float) or not math.isfinite(seconds)
                    or seconds < 0 or seconds <= previous_seconds or not current[0]
                    or any(type(n) is not int or n <= 0 for n in current[1:])
                    or (clock is not None and (clock != current or pts <= previous_pts))):
                raise ValueError('Invalid frame sequence or discontinuous replay clock')
            clock, previous_id, previous_seconds, previous_pts = current, fid, seconds, pts
            stamp = round(seconds * 1_000_000)
            # Epoch and host timestamps differ by design between sessions.
            frames[fid] = (fid, pts, *clock[1:], stamp)
            if production:
                bucket = stamp * hz // 1_000_000
                if bucket not in first and _eligible(frame['objects'], session):
                    first[bucket] = fid

    if (digest.hexdigest() != summary['observations_sha256']
            or len(frames) != summary['processed'] or previous_id != summary['source_frames']
            or len(frames) + summary['replaced'] != previous_id):
        raise ValueError('Replay frame ledger does not reconcile')

    # A dropped production sample can change which frame actually got scored.
    # The review worker records its own scored IDs, including delayed selections.
    ids = list(first.values()) if production else summary.get('evidence_sample_ids')
    samples = None
    if (isinstance(ids, list) and len(ids) == metrics['scored']
            and all(type(i) is int and i in frames for i in ids)
            and all(a < b for a, b in zip(ids, ids[1:]))
            and (not production or (metrics['sampled'] == metrics['scored']
                 and all(metrics.get(k) == 0 for k in ('dropped', 'untimed', 'errors'))))):
        samples = {frames[i] for i in ids}
    return set(frames.values()), samples


def frame_comparison(left: dict, right: dict, live: Path) -> dict:
    """Report exact overlap without pairing by wall time, track identity or class."""
    if (left['source_sha256'] != right['source_sha256']
            or left['source_frames'] != right['source_frames']
            or left['metrics']['hz'] != right['metrics']['hz']):
        raise ValueError('Different replay sources or sampling frequencies')
    a, x = _ledger(left, live, production=True)
    b, y = _ledger(right, live, production=False)
    comparable = x is not None and y is not None
    return dict(shared_frames=len(a & b), production_only_frames=len(a - b),
                candidate_only_frames=len(b - a), shared_samples=len(x & y) if comparable else None,
                production_only_samples=len(x - y) if comparable else None,
                candidate_only_samples=len(y - x) if comparable else None)
