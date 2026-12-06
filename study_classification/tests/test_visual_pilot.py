"""Exercise the offline pilot's evidence and abstention contract."""
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

from PIL import Image

from study_classification import visual_pilot as pilot


def relative_scores(winner, value=.75, *, challenger=None, second=None):
    if challenger is None:
        return {name: value if name == winner else (1 - value) / (len(pilot.SUBTYPE_CLASSES) - 1)
                for name in pilot.SUBTYPE_CLASSES}
    return {name: value if name == winner else second if name == challenger
            else (1 - value - second) / (len(pilot.SUBTYPE_CLASSES) - 2) for name in pilot.SUBTYPE_CLASSES}


class VisualPilotTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))

    def track(self, source=1, *, views=3):
        crop_rows = []
        for index in range(views):
            name = f'{source}-{index}.png'
            with Image.new('RGB', (65, 40), color=(40 + index * 15, 60, 100)) as image:
                image.save(self.root / name)
            crop_rows.append({'path': name, 'pts': -200 + index * 15000})
        return {'track_id': str(UUID(int=source)), 'source_track_id': source,
                'crops': list(reversed(crop_rows))}

    def classify(self, row, outputs):
        scorer = Mock(runtime={'device': 'CPU'}, **{'score.return_value': outputs})
        output = pilot.classify_manifest([row], crops_root=self.root, scorer=scorer)
        return output, scorer

    def test_maps_all_draft_classes_and_preserves_source_identity_and_pts(self):
        rows = [self.track(source) for source in range(1, 5)]
        subtypes = ('passenger_car', 'van', 'large_bus', 'motorcycle')
        scorer = Mock(runtime={'device': 'CPU'},
                      **{'score.side_effect': [[relative_scores(winner)] * 3 for winner in subtypes]})
        result = pilot.classify_manifest(rows, crops_root=self.root, scorer=scorer)
        self.assertTrue(result['exploratory'])
        self.assertFalse(result['field_accepted'])
        self.assertEqual(result['policy']['score_kind'], 'uncalibrated_prompt_softmax')
        self.assertEqual([item['suggested_class'] for item in result['tracks']], ['LV', 'MV', 'HV', 'MC'])
        for row, subtype, output in zip(rows, subtypes, result['tracks'], strict=True):
            self.assertEqual(output['track_id'], row['track_id'])
            self.assertEqual(output['source_track_id'], row['source_track_id'])
            self.assertEqual([view['pts'] for view in output['views']], [-200, 14800, 29800])
            self.assertEqual([view['subtype'] for view in output['views']], [subtype] * 3)
            self.assertTrue(all(len(view['scores']) == len(pilot.PROMPTS) for view in output['views']))
        json.dumps(result, allow_nan=False)

    def test_top_score_margin_and_subtype_agreement_cannot_be_averaged_away(self):
        row = self.track()
        sedan = relative_scores('passenger_car')
        trials = [
            (relative_scores('suv'), 'inconsistent_subtype'),
            (relative_scores('ambiguous_pickup'), 'ambiguous_or_out_of_scope'),
            (relative_scores('bicycle'), 'ambiguous_or_out_of_scope'),
            (relative_scores('person'), 'ambiguous_or_out_of_scope'),
            (relative_scores('background'), 'ambiguous_or_out_of_scope'),
            (relative_scores('passenger_car', .44), 'low_score_or_margin'),
            (relative_scores('passenger_car', .51, challenger='suv', second=.42), 'low_score_or_margin'),
        ]
        for last, reason in trials:
            with self.subTest(reason=reason, first=max(last, key=last.get)):
                result, _ = self.classify(row, [sedan, sedan, last])
                self.assertIsNone(result['tracks'][0]['suggested_class'])
                self.assertEqual(result['tracks'][0]['reason'], reason)

    def test_study_class_consensus_accepts_agreeing_study_classes_across_subtypes(self):
        rows = [self.track(source) for source in range(1, 5)]
        subtypes = [
            ('passenger_car', 'suv', 'small_pickup'),
            ('van', 'minibus', 'small_delivery_vehicle'),
            ('heavy_truck', 'large_bus', 'tractor_trailer'),
            ('motorcycle', 'motorcycle', 'motorcycle'),
        ]
        scorer = Mock(**{'score.side_effect': [[relative_scores(winner) for winner in names] for names in subtypes]})
        result = pilot.classify_manifest(rows, crops_root=self.root, scorer=scorer,
                                         policy=pilot.STUDY_CLASS_POLICY)
        self.assertEqual(result['policy']['id'], pilot.STUDY_CLASS_POLICY)
        self.assertEqual([item['suggested_class'] for item in result['tracks']], ['LV', 'MV', 'HV', 'MC'])
        self.assertEqual({item['reason'] for item in result['tracks']}, {'consistent_study_class'})

    def test_study_class_consensus_retains_evidence_score_and_ambiguity_gates(self):
        sedan = relative_scores('passenger_car')
        suv = relative_scores('suv')
        trials = (
            ([sedan, suv], 'insufficient_views'),
            ([sedan, suv, relative_scores('van')], 'inconsistent_study_class'),
            ([sedan, suv, relative_scores('ambiguous_pickup')], 'ambiguous_or_out_of_scope'),
            ([sedan, suv, relative_scores('small_pickup', .44)], 'low_score_or_margin'),
            ([sedan, suv, relative_scores('small_pickup', .51, challenger='suv', second=.42)], 'low_score_or_margin'),
        )
        for scores, reason in trials:
            with self.subTest(policy=pilot.STUDY_CLASS_POLICY, reason=reason):
                views = [pilot._view(index, output) for index, output in enumerate(scores)]
                self.assertEqual(pilot.decide_views(views, policy=pilot.STUDY_CLASS_POLICY), (None, reason))
                if reason != 'low_score_or_margin':
                    self.assertEqual(pilot.decide_views(views, policy=pilot.STUDY_MARGIN_POLICY), (None, reason))

    def test_study_class_margin_compares_with_different_classes_and_ambiguous_prompts(self):
        sedan = relative_scores('passenger_car', .51, challenger='suv', second=.42)
        suv = relative_scores('suv', .51, challenger='passenger_car', second=.42)
        ambiguous = relative_scores('passenger_car', .51, challenger='ambiguous_pickup', second=.42)
        different_class = relative_scores('passenger_car', .51, challenger='minibus', second=.42)
        weak = relative_scores('passenger_car', .44, challenger='suv', second=.42)
        for last, expected in (
                (sedan, ('LV', 'consistent_study_class')),
                (ambiguous, (None, 'low_score_or_margin')),
                (different_class, (None, 'low_score_or_margin')),
                (weak, (None, 'low_score_or_margin'))):
            with self.subTest(expected=expected, last=last):
                views = [pilot._view(index, output) for index, output in enumerate((sedan, suv, last))]
                self.assertEqual(pilot.decide_views(views, policy=pilot.STUDY_MARGIN_POLICY), expected)
        scorer = Mock(**{'score.return_value': [sedan, suv, sedan]})
        result = pilot.classify_manifest([self.track()], crops_root=self.root, scorer=scorer,
                                         policy=pilot.STUDY_MARGIN_POLICY)
        first = result['tracks'][0]['views'][0]
        self.assertLess(first['margin'], pilot.MIN_MARGIN)
        self.assertGreater(first['decision_margin'], pilot.MIN_MARGIN)

    def test_balanced_class_policy_recovers_split_prompt_support_and_keeps_out_of_scope_veto(self):
        signals = {'passenger_car': .38, 'suv': .32, 'small_pickup': .18}
        remainder = (1 - sum(signals.values())) / (len(pilot.SUBTYPE_CLASSES) - len(signals))
        sedan = {name: signals.get(name, remainder) for name in pilot.SUBTYPE_CLASSES}
        accepted = [pilot._view(index, sedan) for index in range(3)]
        self.assertEqual(pilot.decide_views(accepted), (None, 'low_score_or_margin'))
        self.assertEqual(pilot.decide_views(accepted, policy=pilot.BALANCED_STUDY_POLICY),
                         ('LV', 'consistent_balanced_study_scores'))
        unclear = dict(sedan, passenger_car=.28, small_pickup=.08)
        unclear['ambiguous_pickup'] += .20
        unclear['ambiguous_pickup'], unclear['suv'] = unclear['suv'], unclear['ambiguous_pickup']
        self.assertEqual(pilot.decide_views(accepted[:2] + [pilot._view(2, unclear)],
                                            policy=pilot.BALANCED_STUDY_POLICY),
                         (None, 'ambiguous_or_out_of_scope'))

    def test_balanced_class_policy_keeps_legacy_labels_and_abstains_on_even_prompt_evidence(self):
        baseline = [pilot._view(index, relative_scores('motorcycle')) for index in range(3)]
        self.assertEqual(pilot.decide_views(baseline, policy=pilot.BALANCED_STUDY_POLICY),
                         ('MC', 'consistent_subtype'))
        even = {name: 1 / len(pilot.SUBTYPE_CLASSES) for name in pilot.SUBTYPE_CLASSES}
        self.assertTrue(all(abs(score - .2) < 1e-10 for
                            score in pilot._balanced_study_scores(pilot._view(0, even)).values()))
        self.assertIsNone(pilot.decide_views([pilot._view(index, even) for index in range(3)],
                                            policy=pilot.BALANCED_STUDY_POLICY)[0])

    def test_missing_small_undecodable_and_repeated_pixels_do_not_supply_a_vote(self):
        row = self.track()
        sedan = relative_scores('passenger_car')
        unavailable = self.root / '1-2.png'
        unavailable.unlink()
        for reason in ('missing_crop', 'crop_too_small', 'undecodable_crop', 'repeated_crop_pixels'):
            with self.subTest(reason=reason):
                if reason == 'crop_too_small':
                    with Image.new('RGB', (31, 40)) as small:
                        small.save(unavailable)
                elif reason == 'undecodable_crop':
                    unavailable.write_bytes(b'not an image')
                elif reason == 'repeated_crop_pixels':
                    unavailable.write_bytes((self.root / '1-0.png').read_bytes())
                result, scorer = self.classify(row, [sedan, sedan])
                self.assertEqual(len(scorer.score.call_args.args[0]), 2)
                self.assertIsNone(result['tracks'][0]['suggested_class'])
                self.assertEqual(result['tracks'][0]['reason'], 'insufficient_views')
                self.assertEqual(result['tracks'][0]['views'][-1]['reason'], reason)
                self.assertIsNone(result['tracks'][0]['views'][-1]['score'])
        result, scorer = self.classify(self.track(source=5, views=0), [])
        self.assertEqual(result['tracks'][0]['reason'], 'insufficient_views')
        scorer.score.assert_not_called()

    def test_malformed_identity_timestamps_and_crop_paths_fail_closed(self):
        row = self.track()
        row['crops'][0]['pts'] = row['crops'][1]['pts']
        with self.assertRaisesRegex(ValueError, 'timestamps must be distinct'):
            self.classify(row, [])
        row = self.track()
        row['crops'][0]['path'] = '../unscoped.png'
        with self.assertRaisesRegex(ValueError, 'dot, or parent'):
            self.classify(row, [])
        row = self.track()
        row['track_id'] = 'unknown-id'
        with self.assertRaises(ValueError):
            self.classify(row, [])

    def test_crop_hash_is_checked_on_the_exact_decoded_bytes(self):
        row = self.track()
        for crop in row['crops']:
            crop['sha256'] = sha256((self.root / crop['path']).read_bytes()).hexdigest()
        scores = relative_scores('passenger_car')
        result, _ = self.classify(row, [scores] * 3)
        self.assertEqual(result['tracks'][0]['views'][0]['crop_sha256'], row['crops'][-1]['sha256'])
        row['crops'][0]['sha256'] = '0' * 64
        result, _ = self.classify(row, [scores] * 2)
        self.assertIsNone(result['tracks'][0]['suggested_class'])
        self.assertEqual(result['tracks'][0]['views'][-1]['reason'], 'crop_integrity_mismatch')

    def test_cli_receipt_binds_full_manifest_and_run_to_output(self):
        row = self.track()
        manifest = self.root / 'manifest.json'
        output = self.root / 'predictions.json'
        run = str(UUID(int=81))
        source_sha = 'b' * 64
        manifest.write_text(json.dumps({'tracks': [row], 'run_id': run, 'source_sha256': source_sha,
                                        'time_base_num': 1, 'time_base_den': 30_000}), encoding='utf-8')
        scores = relative_scores('passenger_car')
        scorer = Mock(runtime={'device': 'CPU'}, **{'score.return_value': [scores] * 3})
        args = ['--model-dir', str(self.root), '--manifest', str(manifest), '--crops-root', str(self.root),
                '--output', str(output)]
        with patch.object(pilot, 'TinyClipScorer', return_value=scorer):
            self.assertEqual(pilot.main(args), 0)
            with self.assertRaises(FileExistsError):
                pilot.main(args)
        result = json.loads(output.read_bytes())
        self.assertEqual(result['input_manifest'], {'sha256': sha256(manifest.read_bytes()).hexdigest(),
                                                    'run_id': run, 'source_sha256': source_sha,
                                                    'time_base_num': 1, 'time_base_den': 30_000})

    def test_invalid_scores_fail_closed(self):
        row = self.track()
        scores = relative_scores('van')
        scores['van'] = float('nan')
        with self.assertRaisesRegex(ValueError, 'invalid relative prompt scores'):
            self.classify(row, [scores] * 3)
        with self.assertRaises(ValueError):
            self.classify(row, [relative_scores('van')])

    def test_model_files_require_exact_local_bytes_and_reject_extra_configuration(self):
        raw = b'known asset'
        path = self.root / 'config.json'
        path.write_bytes(raw)
        files = {path.name: (len(raw), sha256(raw).hexdigest())}
        with patch.object(pilot, '_MODEL_FILES', files):
            pilot._verify_model_files(self.root)
            path.write_bytes(raw[::-1])
            with self.assertRaisesRegex(ValueError, 'differs from the pinned snapshot'):
                pilot._verify_model_files(self.root)
            path.write_bytes(raw)
            (self.root / 'processor_config.json').write_bytes(b'{}')
            with self.assertRaisesRegex(ValueError, 'outside the pinned local snapshot'):
                pilot._verify_model_files(self.root)
