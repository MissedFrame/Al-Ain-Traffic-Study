"""Synthetic replay checks without cameras, CUDA, or archived project files."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from compare_live_tracking import compare, VEHICLE_LABELS


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        line = dict(algorithm='line_crossing_v1', anchor='bottom_center', start=[0, .66], end=[1, .66],
                    deadband=.005, stable_observations=2, max_gap_seconds=.5, timezone_name='Asia/Dubai',
                    positive_label='To', negative_label='From', eligible_labels=list(VEHICLE_LABELS),
                    repeat_policy='every_stable_crossing')
        origin = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.rows = []
        for n in range(20):
            bottom = .56 + n * .011
            t = dict(label='truck', detector_label='truck' if n % 2 == 0 or n < 3 else 'bus',
                     confidence=.9, observed=True, box=[.6, bottom-.20, .8, bottom])
            self.rows.append(dict(type='frame', session_id='trial', objects=[t], frame_id=n+1,
                                  timestamp=(origin + timedelta(seconds=n*.04)).isoformat()))
        self.summary = dict(session='trial', test_only=True, processed=len(self.rows), line=line,
                            passages={'negative_to_positive': 1}, runtime=dict(simulated_live=True,
                            live_tracking_profile=dict(tracker=dict(bus_truck_continuity={}))))
        self.save()

    def save(self):
        data = ''.join(json.dumps(r) + '\n' for r in self.rows).encode()
        (self.path / 'observations.ndjson').write_bytes(data)
        self.summary['observations_sha256'] = sha256(data).hexdigest()
        (self.path / 'summary.json').write_text(json.dumps(self.summary))

    def test_alternating_labels_reproduce_one_removed_double_count(self):
        result = compare(self.path, divider=[.5, .38, .5, 1])
        self.assertEqual(result['baseline']['crossings'], 2)
        self.assertEqual(result['candidate']['crossings'], 1)
        self.assertEqual(result['candidate']['confirmed_motor_ids'], 1)
        self.assertEqual(result['candidate']['directions'], result['recorded_directions'])
        self.assertEqual(len(result['removed']), 1)
        self.assertFalse(result['added'])
        self.assertEqual(result, compare(self.path, divider=[.5, .38, .5, 1]))

    def test_frozen_trace_compares_only_the_new_heavy_policy(self):
        result = compare(self.path, divider=[.5,.38,.5,1], compare_heavy=True)
        self.assertEqual(result['baseline_policy'], 'bus_truck_v2')
        self.assertEqual(result['candidate_policy'], 'experimental_heavy_v3')
        self.assertEqual(result['baseline']['crossings'], 1)
        self.assertEqual(result['candidate']['crossings'], 1)
        self.summary['limited'] = True
        self.save()
        with self.assertRaisesRegex(ValueError, 'complete hashed'):
            compare(self.path, compare_heavy=True)

    def test_missing_raw_labels_session_drift_and_changed_digest(self):
        obs = self.path / 'observations.ndjson'
        obs.write_bytes(obs.read_bytes().replace(b'0.9,', b'0.8,'))
        with self.assertRaisesRegex(ValueError, 'digest'):
            compare(self.path)
        del self.rows[-1]['objects'][0]['detector_label']
        self.save()
        with self.assertRaisesRegex(ValueError, 'detector label'):
            compare(self.path)
        self.rows[0]['session_id'] = 'wrong'
        self.save()
        with self.assertRaisesRegex(ValueError, 'Session mismatch'):
            compare(self.path)
