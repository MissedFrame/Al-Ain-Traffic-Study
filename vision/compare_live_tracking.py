"""CPU-only A/B replay of observed boxes, independent of model and camera timing.

Run via the vision environment with one or more replay directories as arguments.
Results measure association sensitivity. The saved boxes have already been rounded
and filtered, and the original detector ordering cannot always be reconstructed.
No class estimates are transferred between track IDs.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime
from hashlib import sha256
from itertools import count
import json
from pathlib import Path
import sys

from motion_tracker import MotionTracker

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend/src'))
from traffic_api.passage_engine import VEHICLE_LABELS, _advance_validated, validate_config


class _Replay:
    def __init__(self, line, *, continuity=False, divider=None):
        self.tracker = MotionTracker(live_continuity=continuity, live_divider=divider)
        self.ids = count(1)
        self.line = line
        self.states = {}
        self.crossings = Counter()
        self.confirmed = set()
        self.bridges = 0

    def frame(self, number, time, detections):
        result = self.tracker.update(detections, number, time, self.ids)
        for ended in result['ended_ids']:
            self.states.pop(ended, None)
        for obj in result['objects']:
            if obj['label'] not in VEHICLE_LABELS:
                continue
            key = obj['track_id']
            if obj['confirmed']:
                self.confirmed.add(key)
            if obj.get('detector_label', obj['label']) != obj['label']:
                self.bridges += 1
            self.states[key], new = _advance_validated(
                self.line, self.states.get(key), box=obj['box'], frame_id=number,
                timestamp=result['timestamp'], confirmed=obj['confirmed'], copy_state=False)
            self.crossings.update((e['frame_after'], e['direction']) for e in new)

    def metrics(self):
        return dict(confirmed_motor_ids=len(self.confirmed), cross_label_observations=self.bridges,
                    crossings=self.crossings.total(),
                    directions=Counter(direction for _, direction in self.crossings.elements()))


def compare(directory, *, divider=None, compare_heavy=False):
    directory = Path(directory)
    summary = json.loads((directory / 'summary.json').read_text(encoding='utf8'))
    if not summary.get('test_only') or not summary['runtime'].get('simulated_live'):
        raise ValueError('Expected a simulated replay')
    profile = summary['runtime'].get('live_tracking_profile', {}).get('tracker', {})
    require_raw = 'bus_truck_continuity' in profile
    line_config = validate_config(summary['line'])
    baseline = _Replay(line_config, continuity=compare_heavy, divider=divider if compare_heavy else None)
    candidate = _Replay(line_config, continuity=True, divider=divider)
    if compare_heavy:
        if not require_raw or not summary.get('observations_sha256') or summary.get('limited'):
            raise ValueError('Heavy continuity requires a complete hashed continuity replay')
        candidate.tracker.configure_live(True, divider, experimental_heavy=True)
    digest = sha256()
    frames = 0
    with (directory / 'observations.ndjson').open('rb') as source:
        for line in source:
            digest.update(line)
            row = json.loads(line)
            if row['session_id'] != summary['session']:
                raise ValueError('Session mismatch')
            if row['type'] != 'frame':
                continue
            frames += 1
            detections = []
            for obj in row['objects']:
                if not obj['observed']:
                    continue
                if require_raw and 'detector_label' not in obj:
                    raise ValueError('Cannot reconstruct a continuity run without the detector label')
                detections.append(dict(label=obj.get('detector_label', obj['label']),
                                       confidence=obj['confidence'], box=obj['box']))
            timestamp = datetime.fromisoformat(row['timestamp'])
            for replay in (baseline, candidate):
                replay.frame(row['frame_id'], timestamp, detections)
    if frames != summary['processed'] or not frames:
        raise ValueError('Incomplete observation ledger')
    if summary.get('observations_sha256', digest.hexdigest()) != digest.hexdigest():
        raise ValueError('Unexpected observation digest')
    return dict(session=summary['session'], observations_sha256=digest.hexdigest(), frames=frames,
                **({'baseline_policy':baseline.tracker.config['bus_truck_continuity']['policy_id'],
                    'candidate_policy':candidate.tracker.config['bus_truck_continuity']['policy_id']}
                   if compare_heavy else {}),
                recorded_directions=summary['passages'], divider=divider, baseline=baseline.metrics(),
                candidate=candidate.metrics(),
                removed=sorted((baseline.crossings - candidate.crossings).elements()),
                added=sorted((candidate.crossings - baseline.crossings).elements()))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directories', type=Path, nargs='+')
    parser.add_argument('--divider', nargs=4, type=float, metavar=('X1', 'Y1', 'X2', 'Y2'))
    parser.add_argument('--compare-heavy', action='store_true',
                        help='Compare released and experimental bus/truck continuity on identical detections')
    args = parser.parse_args()
    for directory in args.directories:
        print(json.dumps(compare(directory, divider=args.divider, compare_heavy=args.compare_heavy), indent=2),
              flush=True)
