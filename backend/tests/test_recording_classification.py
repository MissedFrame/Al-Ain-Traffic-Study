"""Private exploratory receipt verification for immutable observed recordings."""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from traffic_api.recording_classification import (
    ADAPTIVE_PILOT_RECEIPT, PILOT_RECEIPT, _ADAPTIVE_MODEL, _ADAPTIVE_POLICY, _PILOT_MODEL,
    automatic_classification, classification_snapshot,
)


class RecordingClassificationTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.run = {'run_id': '10000000-0000-4000-8000-000000000000',
                    'session_id': '20000000-0000-4000-8000-000000000000',
                    'input_sha256': 'a' * 64, 'run_manifest_sha256': 'b' * 64,
                    'final_status_sha256': 'c' * 64}
        rows = [{'source_track_id': index, 'track_id': f'30000000-0000-4000-8000-00000000000{index}'}
                for index in range(1, 4)]
        scope = {'start_us': 0, 'end_us': 2_000_001}
        self.facts = {'scope': {**scope, 'whole': True}, 'observed_facts_sha256': 'd' * 64,
                      'summary': {'motor_vehicle_tracks': 2},
                      'tracks': [{**row, 'observed_label': label} for row, label in zip(rows, ('car', 'bus', 'person'))]}
        self.payload = {'schema_version': 1, **self.run, 'scope': scope,
                        'observed_facts_sha256': self.facts['observed_facts_sha256'],
                        'model': dict(_PILOT_MODEL),
                        'rows': [{**rows[0], 'study_class': 'LV', 'reason': 'consistent_subtype'},
                                 {**rows[1], 'study_class': 'UNKNOWN', 'reason': 'low_score_or_margin'}]}
        self.unavailable = {'state': 'unavailable'}

    def write(self, payload=None, *, filename=PILOT_RECEIPT, claimed_digest=None):
        payload = self.payload if payload is None else payload
        canonical = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=True,
                               allow_nan=False).encode('ascii')
        digest = claimed_digest or hashlib.sha256(canonical).hexdigest()
        (self.root / filename).write_text(json.dumps({'payload': payload, 'payload_sha256': digest}), encoding='utf-8')
        return digest

    def adaptive_payload(self):
        evidence = {'projection_id': 'e' * 64, 'trajectory_sha256': 'f' * 64, 'raw_log_sha256': '1' * 64}
        self.facts['classification_evidence'] = evidence
        return {**self.payload, 'schema_version': 2, 'evidence': dict(evidence),
                'model': dict(_ADAPTIVE_MODEL), 'policy': dict(_ADAPTIVE_POLICY),
                'rows': [{**self.payload['rows'][0], 'study_class': 'MV', 'reason': 'consistent_enclosed_van_body'},
                         {**self.payload['rows'][1], 'reason': 'insufficient_coherent_evidence'}]}

    def test_verified_full_cohort_exposes_exploratory_classes_only(self):
        self.assertEqual(automatic_classification(self.root, self.run, self.facts), self.unavailable)
        saved = deepcopy(self.facts)
        legacy_digest = self.write()
        self.assertEqual(classification_snapshot(self.root, self.run, self.facts), (
                         {'state': 'exploratory', 'model_id': _PILOT_MODEL['model_id'],
                          'observed_facts_sha256': 'd' * 64,
                          'counts': {'LV': 1, 'MV': 0, 'HV': 0, 'MC': 0, 'UNKNOWN': 1}}, legacy_digest))
        self.assertEqual(self.facts, saved)

    def test_verified_adaptive_receipt_reports_policy_and_exact_digest(self):
        adaptive = self.adaptive_payload()
        digest = self.write(adaptive, filename=ADAPTIVE_PILOT_RECEIPT)
        self.assertEqual(classification_snapshot(self.root, self.run, self.facts), (
            {'state': 'exploratory', 'model_id': _PILOT_MODEL['model_id'],
             'policy_id': _ADAPTIVE_POLICY['policy_id'], 'observed_facts_sha256': 'd' * 64,
             'counts': {'LV': 0, 'MV': 1, 'HV': 0, 'MC': 0, 'UNKNOWN': 1}}, digest))

    def test_adaptive_receipt_rejects_wrong_policy_evidence_and_reason(self):
        adaptive = self.adaptive_payload()
        for changes in ({'model': {**_ADAPTIVE_MODEL, 'revision': 'b' * 40}},
                        {'policy': {**_ADAPTIVE_POLICY, 'selector_sha256': 'b' * 64}},
                        {'policy': {**_ADAPTIVE_POLICY, 'band_us': 200_000.0}},
                        {'evidence': {**adaptive['evidence'], 'raw_log_sha256': 'b' * 64}},
                        {'rows': [{**adaptive['rows'][0], 'study_class': 'LV'}, adaptive['rows'][1]]},
                        {'rows': [adaptive['rows'][0], {**adaptive['rows'][1], 'reason': 'not_evaluated'}]}):
            with self.subTest(changes=changes):
                self.write({**adaptive, **changes}, filename=ADAPTIVE_PILOT_RECEIPT)
                self.assertEqual(classification_snapshot(self.root, self.run, self.facts), (self.unavailable, None))
        self.write(adaptive, filename=ADAPTIVE_PILOT_RECEIPT)
        self.facts.pop('classification_evidence')
        self.assertEqual(classification_snapshot(self.root, self.run, self.facts), (self.unavailable, None))

    def test_payload_version_is_bound_to_receipt_filename_and_duplicate_receipts_fail(self):
        adaptive = self.adaptive_payload()
        self.write(adaptive)
        self.assertEqual(classification_snapshot(self.root, self.run, self.facts), (self.unavailable, None))
        self.write()
        self.write(adaptive, filename=ADAPTIVE_PILOT_RECEIPT)
        self.assertEqual(classification_snapshot(self.root, self.run, self.facts), (self.unavailable, None))
        (self.root / PILOT_RECEIPT).unlink()
        self.write(filename=ADAPTIVE_PILOT_RECEIPT)
        self.assertEqual(classification_snapshot(self.root, self.run, self.facts), (self.unavailable, None))

    def test_unverified_receipts_never_change_authoritative_motor_totals(self):
        for changes in ({'scope': {'start_us': 1, 'end_us': 2_000_001}},
                        {'observed_facts_sha256': 'f' * 64},
                        {'final_status_sha256': 'e' * 64},
                        {'model': {**_PILOT_MODEL, 'weights_sha256': 'f' * 64}},
                        {'rows': self.payload['rows'][:1]},
                        {'rows': [self.payload['rows'][0]] * 2},
                        {'rows': [self.payload['rows'][0], {**self.payload['rows'][1],
                                                           'track_id': self.facts['tracks'][2]['track_id']}]},
                        {'rows': [{**self.payload['rows'][0], 'reason': 'not_evaluated'}, self.payload['rows'][1]]}):
            with self.subTest(changes=changes):
                self.write({**self.payload, **changes})
                self.assertEqual(automatic_classification(self.root, self.run, self.facts), self.unavailable)
        self.write(claimed_digest='0' * 64)
        self.assertEqual(automatic_classification(self.root, self.run, self.facts), self.unavailable)
        self.write()
        path = self.root / PILOT_RECEIPT
        path.write_bytes(path.read_bytes().replace(b'"LV"', b'"MV"'))
        self.assertEqual(automatic_classification(self.root, self.run, self.facts), self.unavailable)

    def test_full_recording_receipt_does_not_cover_trim_or_no_vehicles(self):
        self.write()
        trim = {**self.facts, 'scope': {**self.facts['scope'], 'whole': False}}
        self.assertEqual(automatic_classification(self.root, self.run, trim), self.unavailable)
        empty = {**self.facts, 'summary': {'motor_vehicle_tracks': 0}, 'tracks': []}
        self.assertEqual(automatic_classification(self.root, self.run, empty), self.unavailable)
