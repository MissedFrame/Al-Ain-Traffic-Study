from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

from PIL import Image

from study_classification import uvh26_shadow as shadow
from study_classification.uvh26_matching import TrackMatch


class UVH26ShadowTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.trajectory = self.root / 'trajectory.ndjson'
        self.media = self.root / 'retained-input.mp4'
        self.boxes = {i: (i / 6, 0.2, i / 6 + 0.08, 0.6) for i in range(1, 5)}
        self.tracks = {i: {'track_id': str(UUID(int=i)), 'observed_label': 'car'} for i in self.boxes}
        self.clocks = [n + shift for n in range(0, 1000, 100) for shift in (0, 40)]
        self._write_trajectory()
        self.visits = []
        self.progress = []
        self.enterContext(patch.object(shadow.crops, '_visit_native_crops', self._visit))
        self.detector = Mock(spec=['predict_query_aware'])
        self.detector.predict_query_aware.side_effect = self._predict

    def _write_trajectory(self):
        data = b''
        for pts in self.clocks:
            objects = [[i, 'car', list(b), True, True] for i, b in self.boxes.items() if i != 4 or pts < 200]
            data += shadow.crops._canonical([pts, pts * 1000, [], objects]) + b'\n'
        self.trajectory.write_bytes(data)
        self.source = {'trajectory_bytes': len(data), 'trajectory_sha256': shadow.crops._digest(data),
                       'source_width': 640, 'source_height': 360, 'frames': len(self.clocks),
                       'first_pts': self.clocks[0], 'last_pts': self.clocks[-1],
                       'time_base_num': 1, 'time_base_den': 1000}

    def _visit(self, media, wanted, clocks, run, source, fingerprint, visit, *, cancelled=None):
        self.assertEqual(media, self.media)
        self.assertEqual(clocks, self.clocks)
        self.visits.append(set(wanted))
        for index, pts in enumerate(clocks):
            shadow.crops._check_cancelled(cancelled)
            for item in wanted.pop(pts, ()):
                with Image.new('RGB', (4, 3), (index, 0, 0)) as image:
                    visit(item, image)
        self.assertFalse(wanted)

    def _predict(self, images):
        detections = []
        for image in images:
            pts = self.clocks[int(image[0, 0, 0])]
            if pts % 100 == 0:
                hits = [('Sedan', 0.9, self.boxes[1]), ('Two-wheeler', 0.9, self.boxes[3])]
                if pts in (100, 500):
                    hits.append(('Van', 0.9, self.boxes[2]))
            else:
                # These alternative matches may only feed the unresolved, scheduled motor track.
                hits = [('Bus', 0.9, self.boxes[1]), ('Van', 0.9, self.boxes[2]), ('Sedan', 0.9, self.boxes[3])]
            detections.append(hits)
        return detections

    def _score(self, **options):
        return shadow.score_shadow(media=self.media, trajectory=self.trajectory, source=self.source,
                                   run={}, fingerprint={}, tracks=self.tracks, detector=self.detector,
                                   progress=lambda *entry: self.progress.append(entry), **options)

    def test_recovery_adds_evidence_without_reclassifying_accepted_or_guarded_tracks(self):
        result = self._score()
        first = {row['source_track_id']: row for row in result.first_rows}
        after = {row['source_track_id']: row for row in result.rows}
        self.assertEqual((result.eligible_frames, result.first_frames), (20, 10))
        self.assertEqual(result.recovery_tracks, 1)
        self.assertEqual(result.recovery_frames, 3)
        self.assertEqual(tuple(row['study_class'] for row in first.values()), ('LV', 'UNKNOWN', 'UNKNOWN', 'UNKNOWN'))
        self.assertEqual(first[2]['reason'], 'insufficient_independent_views')
        self.assertEqual(first[3]['reason'], 'motorcycle_family_conflict')
        self.assertEqual(after[2], first[2] | {'study_class': 'MV', 'reason': 'consistent_track_votes'})
        self.assertEqual([after[i] for i in (1, 3, 4)], [first[i] for i in (1, 3, 4)])
        self.assertEqual(self.visits[0], set(range(0, 1000, 100)))
        self.assertTrue(self.visits[0].isdisjoint(self.visits[1]))
        self.assertEqual(self.progress, [('first', 8, 10), ('first', 10, 10), ('recovery', 3, 3)])

    def test_global_budget_de_dupes_shared_frames_and_keeps_track_limits(self):
        windows = {i: (0, 940_000) for i in (1, 2, 3)}
        first_pts = set(range(0, 1000, 100))
        one = shadow._recovery_plan(self.trajectory, self.source, windows, first_pts, {}, shadow.matching_policy(), 1, None)
        self.assertEqual(one, {40: {1, 2, 3}})
        plan = shadow._recovery_plan(self.trajectory, self.source, windows, first_pts, {}, shadow.matching_policy(), 512, None)
        self.assertEqual(len(plan), 3)
        self.assertTrue(all(tracks == {1, 2, 3} for tracks in plan.values()))
        deltas = [b - a for a, b in zip(sorted(plan), sorted(plan)[1:])]
        self.assertTrue(all(delta >= 200 for delta in deltas))

    def test_v5_votes_use_the_v4_recovery_plan_even_for_newly_resolved_tracks(self):
        scored = []

        def evidence(images):
            rows = []
            for image in images:
                pts = self.clocks[int(image[0, 0, 0])]
                scored.append(pts)
                if pts % 100 == 0:
                    # Track 1 is unresolved in v4 but resolved in the first v5 pass.
                    hits = [(1, ('Sedan', .9, self.boxes[1])), (1, ('Van', .4, self.boxes[1]))]
                    if pts in (100, 500):
                        hits.append((2, ('Van', .9, self.boxes[2])))
                else:
                    # Track 2 needs revised matches from its scheduled recovery frames.
                    hits = [(2, ('Van', .9, self.boxes[2])), (2, ('Sedan', .4, self.boxes[2]))]
                hits.append((3, ('Two-wheeler', .9, self.boxes[3])))
                rows.append(hits)
            return rows

        self.detector.predict_query_aware.side_effect = lambda images: [
            [detection for _, detection in frame] for frame in evidence(images)]
        original = self._score()
        expected = (self.visits.copy(), scored.copy())
        self.visits.clear()
        scored.clear()
        self.detector = Mock(spec=['predict_query_evidence'])
        self.detector.predict_query_evidence.side_effect = evidence
        revised = self._score(revised=True)
        self.assertEqual((self.visits, scored), expected)
        self.assertEqual(len(scored), revised.first_frames + revised.recovery_frames)
        self.assertEqual((original.recovery_tracks, revised.recovery_tracks), (2, 2))
        self.assertEqual([r['study_class'] for r in original.rows], ['UNKNOWN'] * 4)
        self.assertEqual([r['study_class'] for r in revised.first_rows], ['LV', 'UNKNOWN', 'UNKNOWN', 'UNKNOWN'])
        self.assertEqual([r['study_class'] for r in revised.rows], ['LV', 'MV', 'UNKNOWN', 'UNKNOWN'])
        self.assertEqual(revised.rows[2]['reason'], 'motorcycle_family_conflict')

    def test_recovery_does_not_thin_the_two_passes_before_combining(self):
        match = TrackMatch('Van', 'MV', 0.9, 1.0)
        first = {2: [(150_000, match), (300_000, match), (600_000, match)]}
        extra = {2: [(40_000, match)]}
        with patch.object(shadow, '_score', side_effect=[first, extra]):
            result = self._score()
        self.assertEqual(result.first_rows[1]['study_class'], 'UNKNOWN')
        self.assertEqual(result.rows[1]['study_class'], 'MV')

    def test_no_recovery_budget_runs_one_pass_and_invalid_caps_fail(self):
        result = self._score(recovery_frame_limit=0)
        self.assertEqual(result.rows, result.first_rows)
        self.assertEqual((result.recovery_frames, result.recovery_tracks, len(self.visits)), (0, 0, 1))
        for bad_limit in (-1, 513, True, 1.5):
            with self.subTest(limit=bad_limit), self.assertRaises(ValueError):
                self._score(recovery_frame_limit=bad_limit)

    def test_incomplete_predictions_and_cancellation_do_not_return_rows(self):
        self.detector.predict_query_aware.side_effect = None
        self.detector.predict_query_aware.return_value = []
        with self.assertRaisesRegex(shadow.pilot.PilotModelError, 'scoring did not complete'):
            self._score()
        self.detector.predict_query_aware.reset_mock()
        with self.assertRaises(InterruptedError):
            self._score(cancelled=lambda: True)
        self.detector.predict_query_aware.assert_not_called()

    def test_tampered_trajectory_fails_before_scoring(self):
        data = self.trajectory.read_bytes()
        self.trajectory.write_bytes(data.replace(b'"car"', b'"bus"', 1))
        with self.assertRaises(ValueError):
            self._score()
        self.detector.predict_query_aware.assert_not_called()


if __name__ == '__main__':
    unittest.main()
