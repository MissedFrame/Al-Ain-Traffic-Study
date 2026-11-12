from dataclasses import replace
import unittest

from study_classification.aggregation import AggregationPolicy, TrackAggregator
from study_classification.contracts import HASH_FIELDS, JobToken


def token(frame=0, seconds=0, track=1, **kwargs):
    return JobToken('11111111-1111-4111-8111-111111111111',
        '22222222-2222-4222-8222-222222222222', track, frame,
        f'2026-01-01T00:00:{seconds:06.3f}Z', '33333333-3333-4333-8333-333333333333',
        'test-model', 'test-taxonomy', 'f'*64, kwargs.pop('observed_label', 'car'), **kwargs)


def provenance():
    return {**dict.fromkeys(HASH_FIELDS, 'f'*64), 'engine': 'openvino', 'device': 'CPU', 'precision': 'float32'}


class AggregationTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.
        self.agg = TrackAggregator(AggregationPolicy(allow_classification=True, min_confidence=.7),
                                   provenance=provenance(), clock=lambda: self.now)

    def test_three_separated_views_use_arithmetic_mean_and_immutable_identity(self):
        vectors = ((.9, .05, .03, .02), (.8, .1, .05, .05), (.7, .2, .05, .05))
        for index, vector in enumerate(vectors):
            job = token(index, index*.5)
            before = repr(job)
            event = self.agg.consume(job, vector)
            self.assertEqual(repr(job), before)
        self.assertEqual(event['study_class'], 'LV')
        self.assertEqual(event['assessment_status'], 'classified')
        self.assertAlmostEqual(event['probabilities'][0], .8)
        self.assertEqual(event['evidence_count'], 3)
        self.assertEqual(event['occurred_at'], job.source_occurred_at)

    def test_duplicate_adjacent_and_out_of_order_views_do_not_inflate(self):
        first = token()
        self.agg.consume(first, (.9, .05, .03, .02))
        self.assertIsNone(self.agg.consume(first, (.9, .05, .03, .02)))
        self.assertIsNone(self.agg.consume(token(1, .2), (.9, .05, .03, .02)))
        self.agg.consume(token(2, 1.), (.9, .05, .03, .02))
        self.assertIsNone(self.agg.consume(token(1, .5), (.9, .05, .03, .02)))
        self.assertEqual(len(next(iter(self.agg.states.values())).evidence), 2)

    def test_conflicting_top_views_require_review(self):
        self.agg.consume(token(), (.9, .05, .03, .02))
        event = self.agg.consume(token(1, .5), (.05, .9, .03, .02))
        self.assertEqual(event['assessment_status'], 'review_required')
        self.assertIsNone(event['study_class'])
        self.assertEqual(event['reason'], 'conflicting_evidence')

    def test_defaults_cannot_promote_a_model(self):
        agg = TrackAggregator(provenance=provenance(), clock=lambda: 0.)
        for index in range(3):
            event = agg.consume(token(index, index*.5), (1., 0., 0., 0.))
        self.assertEqual(event['reason'], 'release_policy_not_approved')
        self.assertIsNone(event['study_class'])

    def test_pending_deadline_is_explicit_unknown_and_late_results_no_class(self):
        self.assertEqual(self.agg.observe(token())['assessment_status'], 'pending')
        self.now = 5.
        event, = self.agg.expire()
        self.assertEqual(event['assessment_status'], 'unknown')
        self.assertEqual(self.agg.expire(), [])
        self.assertEqual(self.agg.consume(token(5, 2.), (1., 0., 0., 0.))['assessment_status'], 'unknown')

    def test_evidence_and_track_state_caps_and_retention(self):
        for index in range(10):
            self.agg.consume(token(index, index*.5), (1., 0., 0., 0.))
        self.assertEqual(len(next(iter(self.agg.states.values())).evidence), 5)
        agg = TrackAggregator(AggregationPolicy(max_tracks=2), provenance=provenance(), clock=lambda: self.now)
        self.assertIsNotNone(agg.observe(token(track=1)))
        self.assertIsNotNone(agg.observe(token(track=2)))
        self.assertIsNone(agg.observe(token(track=3)))
        self.now = 100.
        self.assertIsNotNone(agg.observe(token(track=3)))
        self.assertEqual(len(agg.states), 1)

    def test_person_bicycle_are_not_applicable(self):
        for label in ('person', 'bicycle'):
            event = self.agg.observe(token(track=2 if label == 'person' else 3, observed_label=label))
            self.assertEqual(event['assessment_status'], 'not_applicable')
            self.assertIsNone(event['study_class'])

    def test_invalid_probabilities_fail_instead_of_normalizing(self):
        for vector in ((1, 0, 0), (1.1, -.1, 0, 0), (float('nan'), 0, 0, 1), (.3, .3, .3, .3),
                       (True, 0, 0, 0), ('1', 0, 0, 0)):
            with self.subTest(vector=vector), self.assertRaises(ValueError):
                self.agg.consume(token(), vector)

    def test_fail_preserves_completed_assessment(self):
        for index in range(3):
            self.agg.consume(token(index, index*.5), (1., 0., 0., 0.))
        self.assertIsNone(self.agg.fail(token(4, 2.), 'inference_error'))

    def test_policy_rejects_unbounded_or_correlated_settings(self):
        for kwargs in ({'max_tracks': 513}, {'min_views': 2}, {'max_evidence': 6},
                       {'min_separation_seconds': .1}, {'deadline_seconds': float('nan')}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                AggregationPolicy(**kwargs)


if __name__ == '__main__':
    unittest.main()
