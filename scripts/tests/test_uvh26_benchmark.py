"""Regression tests for replaying UVH-26 against the sealed TinyCLIP cohort."""

import hashlib
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import UUID


BENCHMARK = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'benchmark-uvh26.py'))
CLASSES = ('LV', 'MV', 'HV', 'MC', 'UNKNOWN')


def classification(source_id, study_class, *, track_id=None):
    return {'source_track_id': source_id, 'track_id': track_id or str(UUID(int=source_id)),
            'study_class': study_class}


class CohortComparisonTests(unittest.TestCase):
    def test_pairs_by_saved_track_identity_and_reconciles_both_margins(self):
        baseline = [classification(1, 'UNKNOWN'), classification(2, 'UNKNOWN'), classification(3, 'MV'),
                    classification(4, 'LV'), classification(5, 'MC'), classification(6, 'HV')]
        uvh = [classification(6, 'HV'), classification(2, 'UNKNOWN'), classification(1, 'LV'),
               classification(5, 'MC'), classification(3, 'UNKNOWN'), classification(4, 'MV')]
        uvh[4]['reason'] = 'no_matching_detection'

        result = BENCHMARK['compare_results'](iter(baseline), reversed(uvh))

        self.assertEqual(result['track_count'], 6)
        self.assertEqual(result['counts'], {
            'tinyclip': {'LV': 1, 'MV': 1, 'HV': 1, 'MC': 1, 'UNKNOWN': 2},
            'uvh26': {'LV': 1, 'MV': 1, 'HV': 1, 'MC': 1, 'UNKNOWN': 2},
        })
        for key, count in {'both_unknown': 1, 'tinyclip_unknown_uvh_classified': 1,
                           'tinyclip_classified_uvh_unknown': 1, 'both_classified': 3,
                           'same_class_when_both': 2, 'changed_class_when_both': 1}.items():
            self.assertEqual(result[key], count)
        transitions = result['transitions']
        self.assertEqual(set(transitions), set(CLASSES))
        self.assertEqual({(previous, current): count for previous, destinations in transitions.items()
                          for current, count in destinations.items() if count},
                         {('UNKNOWN', 'LV'): 1, ('UNKNOWN', 'UNKNOWN'): 1, ('MV', 'UNKNOWN'): 1,
                          ('LV', 'MV'): 1, ('MC', 'MC'): 1, ('HV', 'HV'): 1})
        for study_class in CLASSES:
            self.assertEqual(set(transitions[study_class]), set(CLASSES))
            self.assertEqual(sum(transitions[study_class].values()), result['counts']['tinyclip'][study_class])
            self.assertEqual(sum(row[study_class] for row in transitions.values()), result['counts']['uvh26'][study_class])

    def test_rejects_missing_unexpected_repeated_or_swapped_track_identities(self):
        a, b, c = (classification(source_id, 'LV') for source_id in (1, 2, 3))
        baseline = [a, b]
        for uvh in ([a], [a, b, c], [a, c], [a, a], [a, dict(b, track_id=a['track_id'])],
                    [dict(a, track_id=b['track_id']), dict(b, track_id=a['track_id'])]):
            with self.subTest(uvh=uvh), self.assertRaises(ValueError):
                BENCHMARK['compare_results'](baseline, uvh)
        with self.assertRaises(ValueError):
            BENCHMARK['compare_results']([a, a], [a, a])

    def test_rejects_noncanonical_source_ids_uuids_and_study_classes(self):
        valid = classification(31, 'LV')
        for invalid in (dict(valid, source_track_id=True), dict(valid, source_track_id='31'),
                        dict(valid, source_track_id=0), dict(valid, track_id=valid['track_id'].upper()),
                        dict(valid, track_id='missing'), dict(valid, study_class='Sedan')):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                BENCHMARK['compare_results']([invalid], [invalid])

    def test_flags_directional_motorcycle_and_car_to_heavy_disagreements(self):
        scenarios = {
            ('car', 'MC'): 'motorcycle_family_conflict', ('motorcycle', 'LV'): 'motorcycle_family_conflict',
            ('car', 'HV'): 'car_to_heavy_vehicle', ('car', 'LV'): '', ('motorcycle', 'MC'): '',
            ('motorcycle', 'UNKNOWN'): '', ('truck', 'HV'): '', ('bus', 'HV'): '',
        }
        for pair, expected in scenarios.items():
            with self.subTest(pair=pair):
                self.assertEqual(BENCHMARK['review_flag'](*pair), expected)

    def test_reference_metrics_require_exact_saved_ids_and_count_abstentions(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        reference = root / 'reviewed.csv'
        a, b, c = (classification(n, code) for n, code in ((1, 'UNKNOWN'), (2, 'HV'), (3, 'LV')))
        header = 'source_track_id,track_id,study_class\n'
        reference.write_text(header + f"1,{a['track_id']},LV\n2,{b['track_id']},HV\n", encoding='utf-8')
        labels, _ = BENCHMARK['load_reference'](reference, [a, b, c])
        metrics = BENCHMARK['reference_metrics'](labels, [a, b, c])
        self.assertEqual(metrics['scorable_passages'], 2)
        self.assertEqual(metrics['per_class']['LV']['recall'], 0)
        self.assertEqual(metrics['per_class']['HV']['precision'], 1)
        self.assertEqual(metrics['coverage'], 0.5)
        reference.write_text(header + f"1,{b['track_id']},LV\n", encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'unique saved source IDs'):
            BENCHMARK['load_reference'](reference, [a, b])


class SavedEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.report = self.root / 'report'
        (self.report / 'trajectory-cache').mkdir(parents=True)
        self.run = {'run_id': str(UUID(int=100)), 'session_id': str(UUID(int=101)), 'input_sha256': 'a' * 64,
                    'state': 'completed', 'accepted_frames': 4, 'persisted_tracks': 2, 'first_pts': 0,
                    'source_epoch': '2026-01-01T00:00:00Z', 'time_base_num': 1, 'time_base_den': 1000,
                    'retention': {'bytes': 1}}
        self.receipts = {'run_manifest_sha256': 'b' * 64, 'final_status_sha256': 'c' * 64}
        fingerprint = {'run_id': self.run['run_id'], 'source_sha256': self.run['input_sha256'],
                       'run_receipts': self.receipts}
        projection_id = hashlib.sha256(BENCHMARK['crops']._canonical(fingerprint)).hexdigest()
        self.trajectory = self.report / 'trajectory-cache' / f'{projection_id}.ndjson'
        self.car = (0.1, 0.1, 0.4, 0.4)
        self.person = (0.5, 0.5, 0.7, 0.8)
        self.baseline = self.report / BENCHMARK['pilot'].ADAPTIVE_RECEIPT_NAME

        visible_car = [1, 'car', self.car, True, True]
        predicted_car = [1, 'car', self.car, True, False]
        visible_person = [2, 'person', self.person, True, True]
        unconfirmed_person = [2, 'person', self.person, False, True]
        data = b''.join(BENCHMARK['crops']._canonical(row) + b'\n' for row in (
            [0, 0, None, [visible_car, visible_person]],
            [100, 100_000, None, [predicted_car, visible_person]],
            [300, 300_000, None, [visible_car, unconfirmed_person]],
            [600, 600_000, None, [visible_car]],
        ))
        self.trajectory.write_bytes(data)
        source = {key: self.run[key] for key in ('run_id', 'input_sha256', 'first_pts', 'source_epoch',
                                                'time_base_num', 'time_base_den')}
        source.update(self.receipts, frames=4, tracks=2, last_pts=600, last_elapsed_us=600_000,
                      trajectory_bytes=len(data), trajectory_sha256=hashlib.sha256(data).hexdigest(),
                      raw_log_sha256='d' * 64)
        self.trajectory.with_suffix('.json').write_text(json.dumps({'source': source, 'fingerprint': fingerprint}),
                                                        encoding='utf-8')
        observed_facts = self.report / 'observed-facts-v1'
        observed_facts.mkdir()
        index = observed_facts / 'index.sqlite3'
        index.write_bytes(b'synthetic immutable index bytes')
        index_receipt = {'binding': {'mode': 'observed_v1', 'projection_id': projection_id,
                                     'trajectory_sha256': source['trajectory_sha256'], **self.receipts},
                         'index_sha256': hashlib.sha256(index.read_bytes()).hexdigest()}
        (observed_facts / 'receipt.json').write_text(json.dumps(index_receipt), encoding='utf-8')

        pilot = BENCHMARK['pilot']
        self.payload = {key: self.run[key] for key in ('run_id', 'session_id', 'input_sha256')}
        self.payload.update(self.receipts, schema_version=2, observed_facts_sha256='e' * 64,
                            model={'model_id': pilot.MODEL_ID, 'revision': pilot.MODEL_REVISION,
                                   'weights_sha256': pilot.MODEL_SHA256}, policy=pilot._adaptive_policy(),
                            scope={'start_us': 0, 'end_us': 600_001},
                            evidence={'projection_id': projection_id, 'raw_log_sha256': source['raw_log_sha256'],
                                      'trajectory_sha256': source['trajectory_sha256']},
                            rows=[dict(classification(1, 'UNKNOWN'), reason='insufficient_coherent_evidence')])
        self.write_baseline()
        self.enterContext(patch.object(BENCHMARK['crops'], '_sealed_run', return_value=(self.run, self.receipts)))

    def write_baseline(self, *, valid_hash=True):
        digest = hashlib.sha256(BENCHMARK['crops']._canonical(self.payload)).hexdigest()
        self.baseline.write_text(json.dumps({'payload': self.payload,
                                             'payload_sha256': digest if valid_hash else '0' * 64}),
                                 encoding='utf-8')

    def load(self):
        return BENCHMARK['load_evidence'](self.root, self.report)

    def test_shadow_loads_sealed_v3_and_rejects_vehicle_family_violations(self):
        self.run['recording_pilot_policy'] = 'uvh26'
        self.baseline.unlink()
        self.baseline = self.report / BENCHMARK['pilot'].UVH26_RECEIPT_NAME
        self.payload.update(schema_version=3, model={**BENCHMARK['UVH26_MODEL'], 'device': 'cuda'},
                            policy=BENCHMARK['uvh26_policy'](),
                            rows=[dict(classification(1, 'LV'), reason='consistent_track_votes')])
        self.write_baseline()
        evidence = BENCHMARK['load_evidence'](self.root, self.report, shadow=True)
        self.assertEqual(evidence.trajectory, self.trajectory)
        self.assertEqual(evidence.baseline[0]['observed_label'], 'car')
        self.assertEqual(evidence.wanted, {})
        self.payload['rows'][0]['study_class'] = 'MC'
        self.write_baseline()
        with self.assertRaisesRegex(ValueError, 'Invalid production UVH-26 classification decision'):
            BENCHMARK['load_evidence'](self.root, self.report, shadow=True)

    def test_selected_native_timestamps_admit_only_confirmed_observations(self):
        evidence = self.load()

        self.assertEqual(evidence.clocks, [0, 100, 300, 600])
        self.assertEqual(set(evidence.wanted), {0, 300, 600})
        self.assertEqual(evidence.wanted[0], ((0, {1: list(self.car), 2: list(self.person)}),))
        self.assertEqual(evidence.wanted[300], ((300_000, {1: list(self.car)}),))
        self.assertEqual([row['source_track_id'] for row in evidence.baseline], [1])

    def test_rejects_modified_receipt_or_rehashed_wrong_cohort(self):
        self.write_baseline(valid_hash=False)
        with self.assertRaisesRegex(ValueError, 'TinyCLIP receipt'):
            self.load()

        self.payload['rows'] = [dict(classification(2, 'UNKNOWN'), reason='insufficient_coherent_evidence')]
        self.write_baseline()
        with self.assertRaisesRegex(ValueError, 'exact saved motor tracks'):
            self.load()

    def test_rejects_same_size_tampering_of_trajectory_and_facts_index(self):
        original = self.trajectory.read_bytes()
        self.trajectory.write_bytes(original.replace(b'"car"', b'"bus"', 1))
        with self.assertRaisesRegex(ValueError, 'trajectory failed its verified digest'):
            self.load()

        self.trajectory.write_bytes(original)
        index = self.report / 'observed-facts-v1' / 'index.sqlite3'
        index.write_bytes(index.read_bytes().replace(b'index', b'track', 1))
        with self.assertRaisesRegex(ValueError, 'facts index failed'):
            self.load()

    def test_inference_preserves_saved_ids_and_flushes_partial_batch(self):
        evidence = self.load()
        predictions = Mock(side_effect=lambda images: [[('Sedan', .9, self.car), ('Others', .8, self.person)]
                                                       for _ in images])

        def decode(media, wanted, clocks, run, source, fingerprint, visit):
            self.assertEqual(clocks, [0, 100, 300, 600])
            for pts in clocks:
                for view in wanted.pop(pts, ()):
                    visit(view, [[[0, 1, 2]]])
            self.assertFalse(wanted)

        with patch.object(BENCHMARK['crops'], '_visit_native_crops', side_effect=decode):
            rows, sampled = BENCHMARK['run_inference'](evidence, SimpleNamespace(predict=predictions), batch_size=2)

        self.assertEqual(predictions.call_count, 2)
        self.assertEqual(sampled, 3)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['track_id'], evidence.baseline[0]['track_id'])
        self.assertEqual(rows[0]['study_class'], 'LV')
        self.assertEqual(rows[0]['support_span_us'], 600_000)
        self.assertEqual(set(evidence.wanted), {0, 300, 600})

    def test_incomplete_detector_batch_fails_instead_of_turning_tracks_unknown(self):
        evidence = self.load()

        def decode(media, wanted, clocks, run, source, fingerprint, visit):
            visit(wanted[0][0], [[[0, 1, 2]]])

        detector = SimpleNamespace(predict=lambda images: [])
        with patch.object(BENCHMARK['crops'], '_visit_native_crops', side_effect=decode):
            with self.assertRaises(ValueError):
                BENCHMARK['run_inference'](evidence, detector, batch_size=1)


if __name__ == '__main__':
    unittest.main()
