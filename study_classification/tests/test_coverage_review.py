"""Coverage review policy tests. Synthetic CPU inputs, no Studio or GPU needed."""

from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

from study_classification import coverage_review as review
from study_classification.uvh26_matching import TrackMatch


LIGHT = TrackMatch('Sedan', 'LV', .9, .8)
HEAVY = TrackMatch('Bus', 'HV', .9, .8)
UNMAPPED = TrackMatch('MUV', None, .7, .8)
CAR = dict(track_id='a', observed_label='car')
BOX = (.1, .1, .2, .2)


def views(*milliseconds, match=LIGHT):
    return [(t * 1000, match) for t in milliseconds]


class PlanningTests(unittest.TestCase):
    def test_all_subsets_and_displaced_views_are_checked(self):
        observed = views(0, 400, 800)
        # Either extra alone is safe. Both adversarial votes suppress a majority.
        for times in ([200_000], [600_000]):
            self.assertTrue(review._invariant(1, CAR, observed, times))
        self.assertFalse(review._invariant(1, CAR, observed, [200_000, 600_000]))
        self.assertFalse(review._invariant(1, CAR, views(0, 240, 600), [210_000]))
        self.assertFalse(review._invariant(1, CAR, views(0, 240, 600, match=HEAVY), [210_000]))
        with self.assertRaises(ValueError):
            review._invariant(1, CAR, observed, [1, 2, 3, 4])

    def test_shared_frame_requires_every_assignment_to_be_safe(self):
        tracks = {i: CAR for i in range(1, 5)}
        evidence = SimpleNamespace(trajectory=None, source={'source_width': 1280, 'source_height': 720})
        matches = {1: views(*range(0, 1800, 200)), 2: views(0, 300),
                   3: views(0, 300, match=HEAVY), 4: views(0, 300, match=UNMAPPED)}
        frames = [(p, p*1000, None, [(i, 'car', BOX, True, True) for i in tracks])
                  for p in (0, 300, 500, 700, 900, 1100)]
        plan = {500: {1, 2}, 700: {1}}
        original = deepcopy(plan)
        with patch.object(review.crops, '_projection_frames', return_value=frames):
            kept, extra, _ = review._allocate(evidence, tracks, tracks, {0, 300}, matches, plan)
        self.assertEqual(kept, {500: {1, 2}})
        self.assertEqual(extra, {1100: {2}})
        self.assertEqual(plan, original)

    def test_unanimous_endpoint_preserves_first_votes_and_requires_full_span(self):
        baseline = dict(study_class='UNKNOWN', reason='insufficient_support_span')
        original = views(0, 200, 400, 500)
        self.assertEqual(review._suggest(1, CAR, baseline, original),
                         ('LV', 'unanimous_endpoint', [0, 200_000, 500_000]))
        for supplied in (views(0, 200, 400, 499), original + views(30, match=UNMAPPED),
                         original + views(30, match=HEAVY), views(0, 200, 500, match=HEAVY)):
            self.assertIsNone(review._suggest(1, CAR, baseline, supplied))
        for blocked in (dict(baseline, reason='motorcycle_family_conflict'),
                        dict(baseline, reason='car_to_heavy_vehicle'), dict(baseline, study_class='MV')):
            self.assertIsNone(review._suggest(1, CAR, blocked, original))
        self.assertEqual(review._suggest(1, CAR, baseline, views(0, 220, 550)),
                         ('LV', 'supplemental_views', [0, 220_000, 550_000]))


class DiagnosticTests(unittest.TestCase):
    def test_real_query_identity_and_mutual_geometry(self):
        detections = [('Sedan', .55, BOX), ('Van', .5, BOX), ('MUV', .2, BOX)]
        [(key, view)] = review._query_views(12, 240_000, {1: BOX}, {9: detections}, {1})
        self.assertEqual((key, view['query_id'], view['leader']), (1, 9, 'LV'))
        self.assertEqual([label['mapped'] for label in view['hypotheses']], ['LV', 'MV', None])
        # Same geometry from two queries, or a second competing track, must abstain.
        self.assertFalse(list(review._query_views(12, 240_000, {1: BOX}, {9: detections, 7: detections}, {1})))
        self.assertFalse(list(review._query_views(12, 240_000, {1: BOX, 2: BOX}, {9: detections}, {1})))
        with self.assertRaises(ValueError):
            list(review._query_views(12, 240_000, {1: BOX}, {9: detections + [('Bus', .6, (.2,.3,.4,.5))]}, {1}))

    def test_one_vote_per_time_band_and_competing_or_unmapped_veto(self):
        row = dict(CAR, review_only='')
        samples = [dict(leader='LV', stamp_us=t*1000, margin=.1) for t in (0, 100, 200, 300, 500)]
        self.assertEqual(review._temporal(row, samples), (3, .1, 500_000))
        self.assertEqual(row['temporal']['independent_leaders'], {'LV': 3})
        self.assertIsNone(review._temporal(dict(row, review_only='LV'), samples))
        for rival in ('MV', None):
            mixed = [*samples, dict(leader=rival, stamp_us=510_000, margin=.12)]
            self.assertIsNone(review._temporal(dict(CAR, review_only=''), mixed))

    def test_short_continuation_is_advisory_and_nearby_objects_veto_it(self):
        evidence = SimpleNamespace(trajectory=None, source=None)
        for competitor in (False, True):
            rows = {i: dict(CAR, timing_group='too_short', study_class='UNKNOWN', fragment_to=None) for i in (1, 2)}
            frames = []
            for i in range(6):
                box = (.10+.01*i, .1, .30+.01*i, .4)
                objects = [(1 if i < 3 else 2, 'car', box, True, True)]
                if competitor and i == 2:
                    objects.append((3, 'car', box, False, True))
                frames.append((i, i*40_000, None, objects))
            with patch.object(review.crops, '_projection_frames', return_value=frames):
                review._diagnostics(evidence, rows, set(), {}, {})
            self.assertEqual(rows[1]['fragment_to'], None if competitor else 2)
            self.assertEqual([v['study_class'] for v in rows.values()], ['UNKNOWN', 'UNKNOWN'])


class ReplayTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.clocks = [0, 100, 200, 300, 400, 500, 540, 600]
        self.boxes = {i: (i*.2, .1, i*.2 + .12, .3) for i in range(1, 5)}
        trajectory = root / 'trajectory.ndjson'
        data = b''
        for pts in self.clocks:
            objects = [(i, 'car', box, i != 3 or pts >= 500, True) for i, box in self.boxes.items()]
            data += review.crops._canonical([pts, pts*1000, [], objects]) + b'\n'
        trajectory.write_bytes(data)
        source = dict(source_width=640, source_height=360, trajectory_bytes=len(data),
                      trajectory_sha256=review.crops._digest(data), frames=len(self.clocks),
                      first_pts=0, last_pts=600, time_base_num=1, time_base_den=1000)
        receipt = [dict(source_track_id=i, track_id=str(i), observed_label='car',
                        study_class='LV' if i == 4 else 'UNKNOWN', reason=reason)
                   for i, reason in enumerate(('insufficient_support_span', 'no_matched_views',
                                                'no_matched_views', 'consistent_track_votes'), 1)]
        self.evidence = SimpleNamespace(
            trajectory=trajectory, source=source, clocks=self.clocks, run={}, media=None, fingerprint={},
            baseline=receipt, baseline_metadata=dict(policy=deepcopy(review._PRODUCTION), model={'checkpoint_sha256': 'test'}))
        self.detector = SimpleNamespace(provenance={'checkpoint_sha256': 'test'}, predict_query_evidence=self._predict)
        self.visits = []
        self.enterContext(patch.object(review.crops, '_visit_native_crops', self._visit))

    def _visit(self, media, wanted, clocks, run, source, fingerprint, visit, *, cancelled):
        self.visits.append(set(wanted))
        for pts in clocks:
            if pts in wanted:
                visit(pts, np.array([pts]))

    def _predict(self, images):
        result = []
        for image in images:
            pts = int(image[0])
            choices = [(12, ('Sedan', .9, self.boxes[4])), (pts, ('Van', .55, self.boxes[2])),
                       (pts, ('MUV', .5, self.boxes[2]))]
            if pts in (0, 200, 400, 500):
                choices.append((91, ('Sedan', .8, self.boxes[1])))
            result.append(choices)
        return result

    def test_independent_passes_and_advisory_queues(self):
        saved = deepcopy(self.evidence.baseline)
        production, baseline = review.score_coverage(self.evidence, self.detector, candidate=False)
        rows, result = review.score_coverage(self.evidence, self.detector, candidate=True)
        self.assertEqual(self.evidence.baseline, saved)
        self.assertEqual(self.visits[:2], self.visits[2:])
        self.assertEqual(len(self.visits), 4)
        self.assertEqual(result['counts'], baseline['counts'])
        self.assertEqual((result['counts']['UNKNOWN'], result['proposed_counts']['UNKNOWN']), (3, 2))
        self.assertEqual([s['source_track_id'] for s in result['suggestions']], [1])
        self.assertEqual((rows[0]['method'], rows[0]['study_class']), ('unanimous_endpoint', 'UNKNOWN'))
        self.assertEqual(production[0]['selected_stamps_us'], rows[0]['baseline_stamps_us'])
        self.assertEqual((result['temporal_candidates'], rows[1]['temporal_rank']), (1, 1))
        self.assertEqual((rows[1]['temporal_leader'], rows[1]['proposed_class']), ('MV', 'UNKNOWN'))
        self.assertEqual((result['tentative_timing_candidates'], rows[2]['tentative_would_qualify']), (1, True))
        self.assertEqual((baseline['suggestions'], baseline['temporal_candidates']), ([], 0))

    def test_reject_mismatched_receipt_model_or_clock(self):
        for candidate in (False, True):
            for field in ('reason', 'study_class'):
                faulty = deepcopy(self.evidence)
                faulty.baseline[0][field] = 'wrong'
                with self.assertRaisesRegex(ValueError, 'differs from the receipt'):
                    review.score_coverage(faulty, self.detector, candidate=candidate)
            faulty = deepcopy(self.evidence)
            faulty.clocks.pop()
            with self.assertRaisesRegex(ValueError, 'timeline'):
                review.score_coverage(faulty, self.detector, candidate=candidate)
            faulty = deepcopy(self.evidence)
            faulty.baseline_metadata['model']['checkpoint_sha256'] = 'different'
            with self.assertRaisesRegex(ValueError, 'same v5 model'):
                review.score_coverage(faulty, self.detector, candidate=candidate)
