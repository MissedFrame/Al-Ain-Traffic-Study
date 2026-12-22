"""Small synthetic ledgers for the dashboard frame comparison."""

from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from vision.frame_comparison import frame_comparison


class FrameComparisonTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.live = Path(tmp.name)
        self.left = self.replay('left', [1, 2, 4, 5, 6])
        self.right = self.replay('right', [1, 3, 4, 5, 6])
        self.right['evidence_sample_ids'] = [1, 5, 6]

    def replay(self, session, ids):
        folder = self.live / session
        folder.mkdir()
        frames = []
        for fid in ids:
            t = (fid - 1) * 40
            frames.append(dict(type='frame', session_id=session, frame_id=fid,
                               source_time=dict(epoch=session, pts=t, time_base_num=1,
                                                time_base_den=1000, relative_seconds=t/1000),
                               objects=[dict(label='car', box=[0, 0, .2, .4], track_id=session + ':1',
                                             confirmed=True, observed=True)]))
        summary = dict(session=session, source_sha256='same', source_frames=6, processed=len(ids),
                       replaced=6-len(ids), metrics=dict(hz=10, sampled=3, scored=3, dropped=0,
                                                        untimed=0, errors=0))
        self.save(summary, frames)
        return summary

    def load(self, summary):
        path = self.live / summary['session'] / 'observations.ndjson'
        return list(map(json.loads, path.read_bytes().splitlines()))

    def save(self, summary, frames):
        data = b''.join(json.dumps(f).encode() + b'\n' for f in frames)
        (self.live / summary['session'] / 'observations.ndjson').write_bytes(data)
        summary['observations_sha256'] = sha256(data).hexdigest()

    def compare(self):
        return frame_comparison(self.left, self.right, self.live)

    def test_displaced_frames_and_actual_candidate_sample_ids(self):
        self.assertEqual(self.compare(), dict(shared_frames=4, production_only_frames=1,
            candidate_only_frames=1, shared_samples=2, production_only_samples=1,
            candidate_only_samples=1))
        self.right['evidence_sample_ids'] = [1, 4, 6]
        self.assertEqual(self.compare()['shared_samples'], 3)

    def test_first_eligible_motor_in_each_bin(self):
        for change in [dict(label='person'), dict(confirmed=False), dict(observed=False),
                       dict(track_id='other:1'), dict(box=[.1, 0, .1, .5])]:
            with self.subTest(change=change):
                frames = self.load(self.left)
                frames[2]['objects'][0].update(change)
                self.save(self.left, frames)
                self.assertEqual(self.compare()['shared_samples'], 3)

    def test_matching_frame_number_alone_is_insufficient(self):
        frames = self.load(self.right)
        frames[-1]['source_time'].update(pts=201, relative_seconds=.201)
        self.save(self.right, frames)
        result = self.compare()
        self.assertEqual((result['shared_frames'], result['shared_samples']), (3, 1))

    def test_sample_metrics_unavailable_preserves_frame_metrics(self):
        def unavailable():
            result = self.compare()
            self.assertEqual(result['shared_frames'], 4)
            for key in ['shared_samples', 'production_only_samples', 'candidate_only_samples']:
                self.assertIsNone(result[key])

        for key in ['dropped', 'untimed', 'errors', 'scored', 'sampled']:
            with self.subTest(metric=key):
                before = self.left['metrics'][key]
                self.left['metrics'][key] = 1
                unavailable()
                self.left['metrics'][key] = before
        for ids in [None, [1, 4], [1, 4, 4], [1, 2, 6], [True, 4, 6], [1, 6, 4]]:
            with self.subTest(ids=ids):
                self.right['evidence_sample_ids'] = ids
                unavailable()

    def test_no_samples_reports_zero_when_reconciled(self):
        frames = self.load(self.left)
        for frame in frames:
            frame['objects'] = []
        self.save(self.left, frames)
        for summary in (self.left, self.right):
            summary['metrics'].update(sampled=0, scored=0)
        self.right['evidence_sample_ids'] = []
        self.assertEqual(self.compare()['shared_samples'], 0)

    def test_malformed_ledgers_fail_closed(self):
        for key, value in [('observations_sha256', 'bad'), ('source_sha256', 'other'),
                           ('processed', 2), ('source_frames', 7), ('replaced', 3)]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                frame_comparison(dict(self.left, **{key:value}), self.right, self.live)
        frames = self.load(self.left)
        for field in [dict(frame_id=1), dict(session_id='right'),
                      dict(source_time=dict(frames[1]['source_time'], epoch='other')),
                      dict(source_time=dict(frames[1]['source_time'], relative_seconds=0))]:
            modified = [frames[0], dict(frames[1], **field), *frames[2:]]
            self.save(self.left, modified)
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.compare()
