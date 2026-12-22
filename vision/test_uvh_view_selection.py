"""Simulation-only evidence selection must never modify the production vote stream."""

from io import StringIO
from itertools import combinations
import json
import os
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from study_classification.uvh26_matching import TrackMatch
from vision.live_uvh import LiveUVH, MAX_VIEWS, _Votes
from vision.live_uvh_review import ReviewVotes, compare_queries
from vision.test_live_uvh import BOX, SEDAN, SID, TRUCK, frame
from vision.test_live_uvh_review import ambiguous
from vision.uvh_view_selection import SEPARATION, View, select_views, view


class IndependentViewTests(unittest.TestCase):
    def test_maximum_count_and_spacing_against_brute_force(self):
        rng = Random(7)
        for size in range(10):
            for _ in range(20):
                samples = [View(t*40_000, None, rng.random(), False, False)
                           for t in sorted(rng.sample(range(30), size))]
                def viable(seq):
                    return all(b.stamp-a.stamp >= SEPARATION for a,b in zip(seq, seq[1:]))
                expected = max(count for count in range(size+1)
                               if any(viable(s) for s in combinations(samples, count)))
                chosen = select_views(samples)
                self.assertTrue(viable(chosen))
                self.assertEqual(len(chosen), expected)
                if expected == 3:
                    self.assertEqual((chosen[0], chosen[-1]), (samples[0], samples[-1]))

    def test_duplicate_and_reversed_timestamps_rejected(self):
        a = View(1000, None, 0., False, False)
        for other in (a, View(999, None, 1., True, False)):
            with self.assertRaises(ValueError):
                select_views([a, other])

    def test_prefers_line_and_stable_non_clipped_boxes(self):
        match = TrackMatch('Sedan', 'LV', .9, .9)
        def rank(box, unstable=False):
            return view(0, match, box, 640, 360, unstable, line_y=.66).quality
        good = (.1, .4, .3, .66)
        for alternative in (rank(good, True), rank((.1, .1, .3, .4)),
                            rank((0., .4, .2, .66)), rank((.1, .64, .12, .66))):
            self.assertGreater(rank(good), alternative)


class SimulationReviewTests(unittest.TestCase):
    def setUp(self):
        self.stream = StringIO()
        self.review = ReviewVotes(SID, self.stream, hz=10, adaptive=True, legacy=True)
        self.production = _Votes(SID)

    def submit(self, n, queries, *, label='car', flicker=False):
        sample = frame(n, label=label)
        if flicker:
            sample.disagreements = frozenset({1})
        base, _, _ = compare_queries(queries)
        self.assertEqual(self.review.score(sample, queries), self.production.score(sample, base))

    def finish(self):
        self.assertEqual(self.review.expire(), self.production.expire())
        self.assertFalse(self.review.adaptive)
        return json.loads(self.stream.getvalue())

    def test_gate_requires_explicit_simulation_review_and_marker(self):
        with TemporaryDirectory() as tmp:
            for sim, path, marker, enabled in [
                    (True, 'review.ndjson', '1', True), (False, 'review.ndjson', '1', False),
                    (True, '', '1', False), (True, 'review.ndjson', '', False)]:
                with patch.dict(os.environ, TRAFFIC_COMPARE_UVH=marker, TRAFFIC_UVH_REVIEW_PATH=path):
                    worker = LiveUVH(Path(tmp), SID, None, simulate_live=sim)
                    self.assertIs(worker._compare, enabled)

    def test_final_support_independent_of_last_emitted_revision(self):
        for n in (0, 2, 5, 7, 9, 11):
            self.submit(n, [(1, SEDAN)])
        row = self.finish()
        self.assertEqual((row['study_class'], row['candidate_class']), ('LV','LV'))
        self.assertEqual((row['decision_supporting_views'], row['supporting_views']), (3,6))
        self.assertEqual((row['decision_frame_id'], row['frame_id']), (6,12))
        self.assertAlmostEqual(row['decision_score'], .93)
        self.assertAlmostEqual(row['score'], .93)
        self.assertIsNone(row['recovery_class'])

    def test_adaptive_without_decoder_disagreement_keeps_all_real_evidence(self):
        # Greedy admissions at 0,2,5 are LV,MV,LV. The later, stronger
        # observation at 3 keeps temporal separation from both endpoints.
        for n, det in [(0, SEDAN), (2, ('Van', .45, BOX)), (3, SEDAN), (5, SEDAN)]:
            self.submit(n, [(1, det)], flicker=n==2)
        row = self.finish()
        self.assertEqual((row['study_class'], row['recovery_class']), ('UNKNOWN','LV'))
        self.assertEqual(row['candidate_supporting_views'], 3)
        self.assertEqual(row['adaptive']['changed_views'], 1)
        self.assertEqual(row['adaptive']['query_recovered_matches'], 0)
        self.assertEqual(row['adaptive']['disagreement_views'], 0)

    def test_current_matcher_never_adopts_a_review_only_adaptive_label(self):
        streams = [StringIO(), StringIO()]
        reviews = [ReviewVotes(SID, stream, hz=10, adaptive=flag)
                   for stream, flag in zip(streams, (False, True))]
        for n, det in [(0, SEDAN), (2, ('Van', .45, BOX)), (3, SEDAN), (5, SEDAN)]:
            sample = frame(n)
            queries = [(1, det)]
            if n == 2:
                sample.disagreements = frozenset({1})
            official = self.production.score(sample, compare_queries(queries)[1])
            for review in reviews:
                self.assertEqual(review.score(sample, queries), official)
        self.assertEqual(self.production.tracks[1].decision[0], 'UNKNOWN')
        for review in reviews:
            review.expire()
        normal, adaptive = [json.loads(stream.getvalue()) for stream in streams]
        self.assertEqual(normal['study_class'], 'UNKNOWN')
        self.assertEqual(normal['candidate_class'], 'UNKNOWN')
        self.assertNotIn('adaptive', normal)
        self.assertEqual(adaptive['study_class'], 'UNKNOWN')
        self.assertEqual(adaptive['recovery_class'], 'LV')
        self.assertEqual(normal['policy_sha256'], adaptive['policy_sha256'])

    def test_no_bypass_for_family_conflict_or_insufficient_span(self):
        for n in (0, 2, 5):
            self.submit(n, ambiguous(TRUCK))
        row = self.finish()
        self.assertEqual(row['candidate_reason'], 'car_to_heavy_vehicle')
        self.assertIsNone(row['recovery_class'])
        self.setUp()
        for n in (0, 2, 4):
            self.submit(n, ambiguous())
        row = self.finish()
        self.assertIsNone(row['recovery_class'])
        self.assertEqual(row['candidate_reason'], 'insufficient_support_span')

    def test_stream_clear_unmatched_and_bounded_memory(self):
        for n in range(MAX_VIEWS*2 + 12):
            self.submit(n, [(1, SEDAN)])
        self.assertEqual(len(self.review.adaptive[1].matches), MAX_VIEWS*2)
        self.review.clear()
        self.production.clear()
        self.assertFalse(self.review.adaptive)
        self.submit(450, [])
        row = self.finish()
        self.assertEqual(row['candidate_reason'], 'no_matched_views')
        self.assertEqual(row['decision_supporting_views'], 0)
        self.assertIsNone(row['decision_score'])

    def test_known_cannot_be_replaced(self):
        for n in (0,2,5):
            self.submit(n, [(1, SEDAN)])
        for n in range(7,27,2):
            self.submit(n, ambiguous())
        row = self.finish()
        self.assertEqual((row['study_class'],row['candidate_class']), ('LV','MV'))
        self.assertIsNone(row['recovery_class'])

    def test_competing_known_alternatives_cannot_issue_a_suggestion(self):
        # Greedy same-query selection favors van at 0/2/4/6. A higher
        # quality alternate at 1/3/5/7 favors sedan on the same track.
        for n in range(8):
            if n % 2:
                self.submit(n, ambiguous(SEDAN))
            else:
                self.submit(n, ambiguous(('Van', .7, BOX)), flicker=True)
        row = self.finish()
        self.assertEqual(row['study_class'], 'UNKNOWN')
        self.assertEqual((row['adaptive']['query_only_class'], row['candidate_class']), ('MV', 'LV'))
        self.assertIsNone(row['recovery_class'])
