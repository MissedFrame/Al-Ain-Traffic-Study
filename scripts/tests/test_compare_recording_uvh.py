"""Sealed-recording comparison, using synthetic evidence and no camera or GPU."""

import csv
from itertools import combinations
import json
from pathlib import Path
import runpy
import unittest
from unittest.mock import Mock, patch

from scripts.tests import test_uvh26_benchmark as fixtures
from study_classification import recording_evidence_review as review


COMPARE = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'compare-recording-uvh.py'))


class RecordingComparisonTests(unittest.TestCase):
    def setUp(self):
        f = self.fixture = fixtures.SavedEvidenceTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.run['recording_pilot_policy'] = 'uvh26_query_aware'
        f.baseline.unlink()
        f.baseline = f.report / COMPARE['pilot'].UVH26_QUERY_RECEIPT_NAME
        f.payload.update(schema_version=4, model={**COMPARE['UVH26_MODEL'], 'device': 'cuda'},
                         policy=COMPARE['shadow'].query_aware_policy(production=True),
                         processing=dict(first_frames=3, recovery_frames=0, recovery_tracks=0,
                                         model_load_ms=1, first_ms=1, recovery_ms=0),
                         rows=[dict(fixtures.classification(1, 'UNKNOWN'), reason='no_matched_views')])
        f.write_baseline()

    def load(self):
        f = self.fixture
        evidence = COMPARE['BENCHMARK']['load_evidence'](f.root, f.report, shadow=True, query_aware=True)
        evidence.source.update(source_width=640, source_height=360)
        return evidence

    @staticmethod
    def play(media, wanted, clocks, run, source, fingerprint, visit):
        for pts in sorted(wanted):
            visit(pts, [pts])

    def test_replay_uses_native_frames_once_for_both_paths(self):
        evidence = self.load()
        box = self.fixture.car
        detector = Mock()
        detector.predict_query_evidence.return_value = [
            [(12, ('Van', .9, box)), (12, ('MUV', .4, box))]] * 3
        with patch.object(COMPARE['crops'], '_visit_native_crops', self.play):
            rows, summary = COMPARE['compare'](evidence, detector)
        detector.predict_query_evidence.assert_called_once()
        self.assertEqual(summary['eligible_tracks'], 1)
        self.assertEqual((summary['first_frames'], summary['recovery_frames']), (3,0))
        self.assertEqual(summary['suggestions']['MV'], 0)
        self.assertEqual(summary['previous']['UNKNOWN'], 1)
        self.assertEqual(summary['baseline']['MV'], 1)
        self.assertEqual(summary['alternative']['MV'], 1)
        self.assertEqual(rows[0]['review_only'], '')
        self.assertEqual(rows[0]['alternative_supporting_views'], 3)
        self.assertAlmostEqual(rows[0]['alternative_score'], .9)
        self.assertIsNone(rows[0]['previous_score'])
        self.assertAlmostEqual(rows[0]['baseline_score'], .9)
        self.assertEqual(rows[0]['track_id'], self.fixture.payload['rows'][0]['track_id'])
        self.assertFalse((self.fixture.report/'summary.json').exists())
        self.assertEqual(summary['schema_version'], 2)
        self.assertNotIn('method', rows[0])

    def review(self, times, detections, *, label='car', other_label=None, saved='UNKNOWN'):
        evidence = self.load()
        evidence.clocks[:] = times
        evidence.baseline[0].update(observed_label=label, study_class=saved)
        box = self.fixture.car
        seen = []

        def frames(*args):
            for pts in times:
                observed = (other_label or {}).get(pts, label)
                yield pts, pts * 1000, None, [(1, observed, box, True, True)]

        def infer(images):
            ids = [int(image[0]) for image in images]
            seen.extend(ids)
            return [[(q, (name, value, box)) for q, name, value in detections(pts)] for pts in ids]

        model = Mock(spec=['predict_query_evidence'])
        model.predict_query_evidence.side_effect = infer
        with (patch.object(COMPARE['crops'], '_visit_native_crops', self.play),
              patch.object(COMPARE['crops'], '_projection_frames', frames)):
            rows, summary = COMPARE['compare'](evidence, model, evidence_review=True)
        self.assertEqual(len(seen), len(set(seen)))
        self.assertEqual(summary['scored_frames'], len(seen))
        self.assertEqual(summary['shared_frames'] + summary['production_only_frames'], summary['production_frames'])
        self.assertEqual(summary['shared_frames'] + summary['candidate_only_frames'], summary['candidate_frames'])
        self.assertLessEqual(summary['candidate_frames'], summary['production_frames'])
        self.assertEqual(sum(summary['methods'].values()), len(rows))
        self.assertEqual(summary['schema_version'], 3)
        self.assertEqual(summary['selection_policy'], 'revised_evidence_review_v2')
        self.assertGreaterEqual(summary['detector_seconds'], 0)
        self.assertTrue(all(v >= 0 for v in summary['timing'].values()))
        for field in ('saved', 'baseline', 'previous', 'alternative', 'standalone'):
            self.assertEqual(sum(summary[field].values()), len(rows))
        self.assertEqual(summary['guarded'], sum(summary['guards'].values()))
        self.assertEqual(summary['gained'], sum(summary['suggestions'].values()))
        self.assertEqual((summary['withdrawals'], summary['switched']), (0, 0))
        self.assertEqual(rows[0]['alternative'], rows[0]['review_only'] or rows[0]['baseline'])
        return rows[0], summary

    def test_timing_breakdown_keeps_all_tracks_and_disjoint_reasons(self):
        for times, group in [([0, 800], 'too_few_observations'), ([0, 200, 480], 'too_short'),
                             ([0, 80, 600], 'insufficient_spacing'), ([0, 200, 520], 'eligible')]:
            with self.subTest(group=group):
                row, summary = self.review(times, lambda _: [])
                self.assertEqual(row['timing_group'], group)
                self.assertEqual(row['observed_frames'], len(times))
                self.assertEqual(row['observed_span_us'], times[-1]*1000)
                self.assertEqual(summary['timing_groups'], {group: 1})
                self.assertEqual(summary['eligible_unknowns'], {key: int(group == 'eligible')
                                                               for key in ('baseline', 'alternative')})

    def test_resolved_revised_first_pass_gets_no_recovery_despite_old_ambiguity(self):
        times = list(range(0, 901, 40))
        result, summary = self.review(times, lambda _: [(12, 'Sedan', .93), (12, 'Van', .41)])
        self.assertEqual((summary['production_targets'], summary['candidate_targets']), (1, 0))
        self.assertGreater(summary['recovery_frames'], 0)
        self.assertEqual(summary['candidate_recovery_frames'], 0)
        self.assertEqual((result['previous'], result['baseline'], result['alternative']), ('UNKNOWN', 'LV', 'LV'))
        self.assertEqual(result['review_only'], '')
        self.assertEqual(result['supporting_changes'], 0)

    def test_span_extension_reuses_only_a_real_endpoint_and_respects_saved_class(self):
        times = [0, 220, 440, 520]
        detections = lambda _: [(1, 'Sedan', .92)]
        result, summary = self.review(times, detections)
        self.assertEqual(result['method'], 'span_extension')
        self.assertEqual(result['baseline_support_span_us'], 440_000)
        self.assertEqual(result['alternative_support_span_us'], 520_000)
        self.assertEqual((result['review_only'], result['supporting_changes']), ('LV', 1))
        self.assertEqual(summary['gains_by_method'], {'span_extension': 1})
        self.assertEqual((summary['scored_frames'], summary['candidate_targets']), (4, 0))
        result, _ = self.review(times, detections, saved='MV')
        self.assertEqual(result['review_only'], '')
        self.assertEqual((result['standalone'], result['alternative'], result['guard']),
                         ('LV', 'UNKNOWN', 'saved_class'))

    def test_truck_consensus_requires_heavy_history_and_records_original_conflict(self):
        times = [0, 200, 400, 600, 800]
        detections = lambda pts: [(1, 'Truck', .95)] if pts % 400 == 0 else [(1, 'Van', .60)]
        row, summary = self.review(times, detections, label='truck')
        self.assertEqual(row['baseline_reason'], 'conflicting_study_classes')
        self.assertEqual((row['method'], row['alternative'], row['review_only']), ('truck_consensus', 'HV', 'HV'))
        self.assertEqual(json.loads(row['audit'])['original_votes'], {'HV': 3, 'MV': 2})
        self.assertEqual(summary['gains_by_method'], {'truck_consensus': 1})
        row, summary = self.review(times, detections, label='truck', other_label={400: 'car'})
        self.assertFalse(row['consistent_heavy'])
        self.assertEqual((row['method'], row['alternative']), ('baseline', 'UNKNOWN'))
        self.assertEqual(summary['candidate_targets'], 1)
        self.assertEqual(summary['candidate_recovery_frames'], 0)

    def test_unusable_timelines_and_family_vetoes_receive_no_candidate_frames(self):
        for times, hits in (([0, 40, 200, 400], []), ([0, 40, 240, 520], [(1, 'Bus', .98)])):
            row, summary = self.review(times, lambda _: hits)
            self.assertEqual((summary['candidate_targets'], summary['candidate_recovery_frames']), (0, 0))
            self.assertEqual((row['alternative'], row['review_only']), ('UNKNOWN', ''))

    def test_different_recovery_plans_cannot_borrow_each_others_matches(self):
        times = [pts for base in range(0, 801, 100) for pts in (base, base+40)]
        hits = lambda pts: [(1, 'Sedan', .94)] if pts in (0, 200, 540) else []
        with patch.object(COMPARE['shadow'], '_recovery_plan', return_value={40: {1}}):
            row, summary = self.review(times, hits)
        self.assertEqual((summary['recovery_frames'], summary['candidate_recovery_frames']), (1, 1))
        self.assertEqual((summary['production_only_frames'], summary['candidate_only_frames']), (1, 1))
        self.assertEqual((row['production_recovery_pts'], row['candidate_recovery_pts']), ('[40]', '[540]'))
        self.assertEqual((row['baseline'], row['alternative'], row['method']), ('UNKNOWN', 'LV', 'revised_recovery'))
        self.assertEqual(summary['gains_by_method'], {'revised_recovery': 1})
        target = self.fixture.root/'output/vision/job/recording'
        COMPARE['BENCHMARK']['_publish_results'](target, tuple(row), [row], summary)
        with (target/'tracks.csv').open(encoding='utf-8', newline='') as handle:
            self.assertEqual(next(csv.DictReader(handle))['alternative'], 'LV')
        self.assertEqual(json.loads((target/'summary.json').read_bytes()), summary)
        self.assertFalse((self.fixture.report/'summary.json').exists())
        with patch.object(COMPARE['shadow'], '_recovery_plan', return_value={540: {1}}):
            row, summary = self.review(times, hits)
        self.assertEqual(summary['shared_recovery_frames'], 1)
        self.assertEqual((row['baseline'], row['alternative'], row['review_only']), ('LV', 'LV', ''))

    def test_recovery_never_exceeds_global_or_recording_limit(self):
        evidence = self.load()
        keys = list(range(1, 145))
        windows = {k: (0, 2_000_000) for k in keys}
        targets = {k: dict(independent_views=2, supporting_views=2) for k in keys}
        frames = [(k, k*1000, None, [(k, 'car', self.fixture.car, True, True)]) for k in keys]
        for limit in (0, 4, 128, 512):
            with patch.object(COMPARE['crops'], '_projection_frames', return_value=iter(frames)):
                chosen = review.recovery_plan(evidence, windows, {1}, targets, dict.fromkeys(keys, ()), limit)
            self.assertEqual(len(chosen), min(128, limit))
            self.assertNotIn(1, chosen)

    def test_temporal_slot_index_matches_inserting_each_possible_observation(self):
        def count(stamps):
            last, n = -200, 0
            for stamp in sorted(stamps):
                if stamp - last >= 200:
                    last = stamp
                    n += 1
            return n

        grid = range(0, 641, 80)
        for length in range(len(grid)+1):
            for stamps in combinations(grid, length):
                index = review._independent_bounds(stamps, 200)
                for stamp in range(0, 681, 40):
                    self.assertEqual(review._adds_view(index, stamp, 200),
                                     count((*stamps, stamp)) > count(stamps), (stamps, stamp))

    def test_earlier_recovery_keeps_a_later_first_pass_vote_independent(self):
        # 960 is only 160 ms before 1120 but leaves 1200 as an independent
        # endpoint. The 1080 alternative would crowd out both original views.
        times = [0, 40, 500, 540, 900, 960, 1000, 1080, 1120, 1200]
        hits = lambda pts: [(1, 'SUV', .9)] if pts in (540, 960, 1080, 1120, 1200) else []
        with patch.object(COMPARE['shadow'], '_recovery_plan', return_value={40: {1}, 540: {1}, 960: {1}}):
            row, summary = self.review(times, hits, saved='LV')
        self.assertEqual(row['candidate_recovery_pts'], '[40, 540, 960]')
        self.assertEqual((row['baseline'], row['standalone'], row['alternative']), ('LV', 'LV', 'LV'))
        self.assertEqual(row['standalone_supporting_views'], 3)
        self.assertEqual((summary['guarded'], summary['standalone_withdrawals']), (0, 0))

    def test_omitting_competitor_cannot_become_a_suggested_gain(self):
        times = [0, 200, 400, 600, 800, 1000, 1200, 1240]
        hits = lambda pts: [] if pts == 1200 else [(1, 'Sedan' if pts < 800 else 'Van', .92)]
        with patch.object(COMPARE['shadow'], '_recovery_plan', return_value={1240: {1}}):
            row, summary = self.review(times, hits)
        self.assertEqual((row['baseline'], row['standalone'], row['alternative']), ('UNKNOWN', 'LV', 'UNKNOWN'))
        self.assertEqual(row['guard'], 'unsupported_gain')
        self.assertEqual(row['standalone_supporting_changes'], 0)
        self.assertEqual((row['baseline_independent_views'], row['standalone_independent_views']), (7, 6))
        self.assertEqual(row['alternative_reason'], 'conflicting_study_classes')
        self.assertEqual(summary['guards'], {'unsupported_gain': 1})
        self.assertEqual((summary['standalone_gained'], summary['gained']), (1, 0))
        self.assertEqual(summary['candidate_recovery_frames'], 0)

    def test_withdrawals_are_visible_and_production_support_is_preserved(self):
        times = [pts for base in range(0, 801, 100) for pts in (base, base+40)]
        hits = lambda pts: [(1, 'Sedan', .94)] if pts in (0, 200, 740) else []
        with patch.object(COMPARE['shadow'], '_recovery_plan', return_value={740: {1}}):
            row, summary = self.review(times, hits, saved='LV')
        self.assertEqual((row['baseline'], row['alternative'], row['review_only']), ('LV', 'LV', ''))
        self.assertEqual((row['standalone'], row['guard']), ('UNKNOWN', 'withdrawal'))
        self.assertEqual(row['standalone_supporting_views'], 2)
        self.assertEqual(row['alternative_supporting_views'], 3)
        self.assertEqual((summary['gained'], summary['standalone_withdrawals'], summary['guarded']), (0, 1, 1))
        self.assertEqual(summary['suggestions']['LV'], 0)

    def test_raw_class_switch_is_exported_separately_from_protected_result(self):
        times = [0, 40, 80, 300, 340, 380, 600, 640, 680]
        hits = lambda pts: [] if pts % 300 == 0 else [(1, 'Sedan' if pts % 300 == 40 else 'Van', .92)]
        with (patch.object(COMPARE['shadow'], '_recovery_plan', return_value={40: {1}, 340: {1}, 640: {1}}),
              patch.object(review, 'recovery_plan', return_value={80: {1}, 380: {1}, 680: {1}})):
            row, summary = self.review(times, hits, saved='LV')
        self.assertEqual((row['baseline'], row['standalone'], row['alternative']), ('LV', 'MV', 'LV'))
        self.assertEqual(row['guard'], 'class_switch')
        self.assertEqual((summary['standalone_switched'], summary['guarded']), (1, 1))

    def test_shared_observation_with_two_close_calls_wins_one_frame_budget(self):
        evidence = self.load()
        windows = {k: (0, 900_000) for k in (1, 2, 3, 4)}
        targets = {k: dict(independent_views=2, supporting_views=2) for k in windows}
        targets[4] = dict(independent_views=0, supporting_views=0)
        def frame(pts, *keys):
            return pts, pts*1000, None, [(k, 'car', self.fixture.car, True, True) for k in keys]
        with patch.object(COMPARE['crops'], '_projection_frames',
                          return_value=iter([frame(40, 1), frame(80, 4), frame(120, 2, 3)])):
            plan = review.recovery_plan(evidence, windows, set(), targets, dict.fromkeys(windows, ()), 1)
        self.assertEqual(plan, {120: {2, 3}})

    def test_skipped_planned_native_frame_cannot_publish_a_partial_review(self):
        def incomplete(media, wanted, clocks, run, source, fingerprint, visit):
            visit(min(wanted), [0])
        detector = Mock()
        detector.predict_query_evidence.return_value = [[]]
        with patch.object(COMPARE['crops'], '_visit_native_crops', incomplete), self.assertRaisesRegex(
                ValueError, 'every planned'):
            COMPARE['compare'](self.load(), detector, evidence_review=True)

    def test_never_replaces_saved_or_baseline_labels(self):
        f = self.fixture
        detector = Mock()
        detector.predict_query_evidence.return_value = [
            [(12, ('Van', .9, f.car)), (12, ('MUV', .4, f.car))]] * 3
        for saved, reason in [('LV','consistent_track_votes'), ('UNKNOWN','car_to_heavy_vehicle')]:
            f.payload['rows'][0].update(study_class=saved,reason=reason)
            f.write_baseline()
            with patch.object(COMPARE['crops'], '_visit_native_crops', self.play):
                rows, summary = COMPARE['compare'](self.load(), detector)
            self.assertEqual(rows[0]['review_only'], '')
            self.assertEqual(sum(summary['suggestions'].values()), 0)

    def test_missing_result_refuses_partial_coverage(self):
        detector = Mock()
        detector.predict_query_evidence.return_value = [[], []]
        with patch.object(COMPARE['crops'], '_visit_native_crops', self.play), self.assertRaises(ValueError):
            COMPARE['compare'](self.load(), detector)

    def test_revised_receipt_requires_exact_policy_and_version(self):
        f = self.fixture
        f.run['recording_pilot_policy'] = 'uvh26_revised_matching'
        f.baseline.unlink()
        f.baseline = f.report / COMPARE['pilot'].UVH26_REVISED_RECEIPT_NAME
        f.payload.update(schema_version=5, policy=COMPARE['shadow'].query_aware_policy(
            production=True, revised=True))
        f.write_baseline()
        load = COMPARE['BENCHMARK']['load_evidence']
        evidence = load(f.root, f.report, shadow=True, query_aware=True, revised=True)
        self.assertEqual(evidence.run['recording_pilot_policy'], 'uvh26_revised_matching')
        with self.assertRaises(ValueError):
            self.load()
        f.payload['policy'] = COMPARE['shadow'].query_aware_policy(production=True)
        f.write_baseline()
        with self.assertRaises(ValueError):
            load(f.root, f.report, shadow=True, query_aware=True, revised=True)

    def test_processing_binding_and_mutual_exclusion(self):
        f = self.fixture
        for val in (-1, True, 5):
            f.payload['processing']['first_frames'] = val
            f.write_baseline()
            with self.assertRaisesRegex(ValueError, 'processing evidence'):
                self.load()
        f.payload['processing']['first_frames'] = 3
        f.payload['policy']['recovery_frame_limit'] = 250
        f.write_baseline()
        with self.assertRaisesRegex(ValueError, 'receipt does not match'):
            self.load()
        (f.report / COMPARE['pilot'].UVH26_RECEIPT_NAME).touch()
        with self.assertRaisesRegex(ValueError, 'Conflicting'):
            self.load()

    def test_refuses_invalid_run_and_existing_or_outside_output(self):
        root = self.fixture.root
        with self.assertRaises(ValueError):
            COMPARE['load_recording'](root, '../invalid')
        out = root / 'output/vision/job/recording'
        self.assertEqual(COMPARE['destination'](root, out), out)
        out.mkdir(parents=True)
        for path in [out, root/'data/run', out/'..'/'other']:
            with self.assertRaises(ValueError):
                COMPARE['destination'](root, path)
