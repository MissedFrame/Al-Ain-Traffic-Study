"""Private exploratory receipt verification for immutable observed recordings."""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from dataset_tools.capture_classes import NO_CAPTURE_CLASS, load_capture_taxonomy
from traffic_api.recording_classification import (
    ADAPTIVE_PILOT_RECEIPT, PILOT_RECEIPT, UVH26_PILOT_RECEIPT, UVH26_QUERY_RECEIPT, UVH26_REVISED_RECEIPT,
    ZERO_SHOT_RECEIPT,
    _ADAPTIVE_MODEL, _ADAPTIVE_POLICY, _PILOT_MODEL,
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

    def uvh26_payload(self):
        from study_classification.recording_uvh26 import UVH26_MODEL, uvh26_policy

        adaptive = self.adaptive_payload()
        self.run['recording_pilot_policy'] = 'uvh26'
        return {**adaptive, 'schema_version': 3, 'model': {**UVH26_MODEL, 'device': 'cuda'},
                'policy': uvh26_policy(),
                'rows': [{**self.payload['rows'][0], 'reason': 'consistent_track_votes'},
                         {**self.payload['rows'][1], 'reason': 'insufficient_independent_views'}]}

    def zero_shot_payload(self):
        from study_classification import zero_shot_policy
        from study_classification.recording_zero_shot import zero_shot_model

        adaptive = self.adaptive_payload()
        self.run['recording_pilot_policy'] = 'siglip2_zero_shot'
        return {**adaptive, 'schema_version': 6, 'model': zero_shot_model('cuda'), 'policy': zero_shot_policy.policy(),
                'processing': {'scored_views': 9, 'model_load_ms': 4000, 'scoring_ms': 600},
                'rows': [{**self.payload['rows'][0], 'study_class': 'MV', 'capture_class': 'VAN',
                          'reason': 'highest_total_score'},
                         {**self.payload['rows'][1], 'study_class': 'UNKNOWN', 'capture_class': None,
                          'reason': 'background_beats_vehicle'}]}

    def trained_head_payload(self):
        from study_classification import zero_shot_policy

        zero_shot = self.zero_shot_payload()
        self.run['recording_pilot_policy'] = 'siglip2_trained_head'
        return {**zero_shot, 'policy': zero_shot_policy.head_policy(),
                'rows': [{**zero_shot['rows'][0], 'reason': 'trained_head_with_zero_shot_scores'}, zero_shot['rows'][1]]}

    def capture_counts(self, **counted):
        capture_classes = [item['code'] for item in load_capture_taxonomy()['classes']]
        return {**dict.fromkeys((*capture_classes, NO_CAPTURE_CLASS), 0), **counted}

    def test_verified_zero_shot_summary_names_its_model_and_policy(self):
        zero_shot = self.zero_shot_payload()
        saved = deepcopy(self.facts)
        digest = self.write(zero_shot, filename=ZERO_SHOT_RECEIPT)
        self.assertEqual(classification_snapshot(self.root, self.run, self.facts), (
            {'state': 'exploratory', 'model_id': 'google/siglip2-base-patch16-256',
             'policy_id': 'zero_shot_track_v4', 'observed_facts_sha256': 'd' * 64,
             'counts': {'LV': 0, 'MV': 1, 'HV': 0, 'MC': 0, 'UNKNOWN': 1},
             'capture_counts': self.capture_counts(VAN=1, NO_CAPTURE_CLASS=1)}, digest))
        self.assertEqual(self.facts, saved)

    def test_verified_trained_head_summary_names_the_rule_that_used_the_head(self):
        digest = self.write(self.trained_head_payload(), filename=ZERO_SHOT_RECEIPT)
        self.assertEqual(classification_snapshot(self.root, self.run, self.facts), (
            {'state': 'exploratory', 'model_id': 'google/siglip2-base-patch16-256',
             'policy_id': 'zero_shot_head_track_v5', 'observed_facts_sha256': 'd' * 64,
             'counts': {'LV': 0, 'MV': 1, 'HV': 0, 'MC': 0, 'UNKNOWN': 1},
             'capture_counts': self.capture_counts(VAN=1, NO_CAPTURE_CLASS=1)}, digest))

    def test_a_receipt_of_one_zero_shot_rule_is_not_accepted_for_a_recording_sealed_with_the_other(self):
        self.write(self.trained_head_payload(), filename=ZERO_SHOT_RECEIPT)
        self.run['recording_pilot_policy'] = 'siglip2_zero_shot'
        self.assertEqual(automatic_classification(self.root, self.run, self.facts), {'state': 'unavailable'})
        (self.root / ZERO_SHOT_RECEIPT).unlink()
        self.write(self.zero_shot_payload(), filename=ZERO_SHOT_RECEIPT)
        self.run['recording_pilot_policy'] = 'siglip2_trained_head'
        self.assertEqual(automatic_classification(self.root, self.run, self.facts), {'state': 'unavailable'})

    def test_a_head_reason_is_not_accepted_from_the_rule_without_a_head(self):
        zero_shot = self.zero_shot_payload()
        zero_shot['rows'][0]['reason'] = 'trained_head_with_zero_shot_scores'
        self.write(zero_shot, filename=ZERO_SHOT_RECEIPT)
        self.assertEqual(automatic_classification(self.root, self.run, self.facts), {'state': 'unavailable'})

    def test_a_trained_head_receipt_must_pin_the_head_that_is_installed(self):
        trained_head = self.trained_head_payload()
        trained_head['policy'] = {**trained_head['policy'], 'head_weights_sha256': '0' * 64}
        self.write(trained_head, filename=ZERO_SHOT_RECEIPT)
        self.assertEqual(automatic_classification(self.root, self.run, self.facts), {'state': 'unavailable'})

    def test_zero_shot_capture_counts_name_every_capture_class_and_cover_the_cohort(self):
        self.write(self.zero_shot_payload(), filename=ZERO_SHOT_RECEIPT)
        capture_counts = automatic_classification(self.root, self.run, self.facts)['capture_counts']
        self.assertEqual(list(capture_counts),
                         [*(item['code'] for item in load_capture_taxonomy()['classes']), NO_CAPTURE_CLASS])
        self.assertEqual(sum(capture_counts.values()), self.facts['summary']['motor_vehicle_tracks'])

    def test_zero_shot_counts_a_tie_without_a_capture_class_and_keeps_an_unmapped_vehicle_as_other(self):
        zero_shot = self.zero_shot_payload()
        zero_shot['rows'] = [{**zero_shot['rows'][0], 'study_class': 'LV', 'capture_class': None},
                             {**zero_shot['rows'][1], 'capture_class': 'OTHER', 'reason': 'unmapped_vehicle_type'}]
        self.write(zero_shot, filename=ZERO_SHOT_RECEIPT)
        summary = automatic_classification(self.root, self.run, self.facts)
        self.assertEqual(summary['counts'], {'LV': 1, 'MV': 0, 'HV': 0, 'MC': 0, 'UNKNOWN': 1})
        self.assertEqual(summary['capture_counts'], self.capture_counts(OTHER=1, NO_CAPTURE_CLASS=1))

    def test_zero_shot_accepts_an_open_capture_class_and_a_tie_inside_one_study_class(self):
        zero_shot = self.zero_shot_payload()
        zero_shot['rows'] = [{**zero_shot['rows'][0], 'study_class': 'LV', 'capture_class': None},
                             {**zero_shot['rows'][1], 'capture_class': 'OTHER', 'reason': 'unmapped_vehicle_type'}]
        self.write(zero_shot, filename=ZERO_SHOT_RECEIPT)
        self.assertEqual(automatic_classification(self.root, self.run, self.facts)['counts'],
                         {'LV': 1, 'MV': 0, 'HV': 0, 'MC': 0, 'UNKNOWN': 1})

    def test_zero_shot_counts_a_three_wheeler_in_its_capture_class_and_never_as_a_study_class(self):
        zero_shot = self.zero_shot_payload()
        first, second = zero_shot['rows']
        three_wheeler = {**second, 'capture_class': 'THREE_WHEELER', 'reason': 'unmapped_vehicle_type'}
        self.write({**zero_shot, 'rows': [first, three_wheeler]}, filename=ZERO_SHOT_RECEIPT)
        summary = automatic_classification(self.root, self.run, self.facts)
        self.assertEqual(summary['counts'], {'LV': 0, 'MV': 1, 'HV': 0, 'MC': 0, 'UNKNOWN': 1})
        self.assertEqual(summary['capture_counts'], self.capture_counts(VAN=1, THREE_WHEELER=1))
        for changes in ({'study_class': '3W'}, {'study_class': 'MC'}, {'reason': 'highest_total_score'}):
            with self.subTest(changes=changes):
                self.write({**zero_shot, 'rows': [first, {**three_wheeler, **changes}]}, filename=ZERO_SHOT_RECEIPT)
                self.assertEqual(classification_snapshot(self.root, self.run, self.facts), (self.unavailable, None))

    def test_zero_shot_rejects_changed_model_policy_processing_and_rows(self):
        zero_shot = self.zero_shot_payload()
        first, second = zero_shot['rows']
        for changes in ({'model': {**zero_shot['model'], 'revision': 'b' * 40}},
                        {'model': {**zero_shot['model'], 'device': 'mps'}},
                        {'policy': {**zero_shot['policy'], 'crop_margin': 0.5}},
                        {'policy': {**zero_shot['policy'], 'prompts_sha256': 'b' * 64}},
                        {'evidence': {**zero_shot['evidence'], 'raw_log_sha256': 'b' * 64}},
                        {'processing': {**zero_shot['processing'], 'scored_views': 11}},
                        {'processing': {**zero_shot['processing'], 'scoring_ms': 1.5}},
                        {'processing': {'first_frames': 1}},
                        {'rows': [{**first, 'capture_class': 'CAR'}, second]},
                        {'rows': [{**first, 'capture_class': 'SEDAN'}, second]},
                        {'rows': [{**first, 'reason': 'consistent_track_votes'}, second]},
                        {'rows': [first, {**second, 'capture_class': 'VAN'}]},
                        {'rows': [first, {**second, 'capture_class': 'OTHER'}]},
                        {'rows': [{key: value for key, value in first.items() if key != 'capture_class'}, second]}):
            with self.subTest(changes=changes):
                self.write({**zero_shot, **changes}, filename=ZERO_SHOT_RECEIPT)
                self.assertEqual(classification_snapshot(self.root, self.run, self.facts), (self.unavailable, None))

    def test_zero_shot_receipt_and_policy_must_belong_together(self):
        zero_shot = self.zero_shot_payload()
        self.write(zero_shot, filename=ZERO_SHOT_RECEIPT)
        for policy in ('uvh26_revised_matching', 'adaptive', None):
            with self.subTest(policy=policy):
                other = {**self.run, 'recording_pilot_policy': policy}
                self.assertEqual(classification_snapshot(self.root, other, self.facts), (self.unavailable, None))
        (self.root / ZERO_SHOT_RECEIPT).unlink()
        self.write(self.uvh26_payload(), filename=UVH26_PILOT_RECEIPT)
        self.run['recording_pilot_policy'] = 'siglip2_zero_shot'
        self.assertEqual(classification_snapshot(self.root, self.run, self.facts), (self.unavailable, None))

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

    def test_verified_uvh26_summary_keeps_the_sealed_motor_cohort(self):
        uvh26 = self.uvh26_payload()
        saved = deepcopy(self.facts)
        digest = self.write(uvh26, filename=UVH26_PILOT_RECEIPT)
        self.assertEqual(classification_snapshot(self.root, self.run, self.facts), (
            {'state': 'exploratory', 'model_id': 'iisc-aim/UVH-26/UVH-26-MV-RT-DETRv2-S.pth',
             'policy_id': 'uvh26_saved_track_v1', 'observed_facts_sha256': 'd' * 64,
             'counts': {'LV': 1, 'MV': 0, 'HV': 0, 'MC': 0, 'UNKNOWN': 1}}, digest))
        self.assertEqual(self.facts, saved)

    def test_uvh26_policy_is_required_and_receipts_for_other_policies_fail(self):
        uvh26 = self.uvh26_payload()
        self.write(uvh26, filename=UVH26_PILOT_RECEIPT)
        for policy in ('adaptive', None):
            with self.subTest(policy=policy):
                historical = {**self.run, 'recording_pilot_policy': policy}
                self.assertEqual(classification_snapshot(self.root, historical, self.facts), (self.unavailable, None))

        adaptive = self.adaptive_payload()
        self.write(adaptive, filename=ADAPTIVE_PILOT_RECEIPT)
        self.assertEqual(classification_snapshot(self.root, self.run, self.facts), (self.unavailable, None))
        (self.root / UVH26_PILOT_RECEIPT).unlink()
        self.assertEqual(classification_snapshot(self.root, self.run, self.facts), (self.unavailable, None))
        self.write(uvh26, filename=ADAPTIVE_PILOT_RECEIPT)
        self.assertEqual(classification_snapshot(self.root, self.run, self.facts), (self.unavailable, None))
        self.assertEqual(classification_snapshot(self.root, {**self.run, 'recording_pilot_policy': 'adaptive'},
                                                self.facts), (self.unavailable, None))

    def test_query_aware_results_require_v4_and_valid_processing_totals(self):
        from study_classification.uvh26_shadow import query_aware_policy

        payload = self.uvh26_payload()
        self.run['recording_pilot_policy'] = 'uvh26_query_aware'
        self.facts['summary']['observed_frames'] = 40
        processing = {'first_frames': 20, 'recovery_frames': 2, 'recovery_tracks': 1,
                      'model_load_ms': 100, 'first_ms': 120, 'recovery_ms': 30}
        payload.update(schema_version=4, policy=query_aware_policy(production=True), processing=processing)
        self.write(payload, filename=UVH26_QUERY_RECEIPT)
        result = automatic_classification(self.root, self.run, self.facts)
        self.assertEqual(result['policy_id'], 'uvh26_query_aware_v1')
        self.assertEqual(result['processing'], processing)
        self.assertEqual(set(result), {'state', 'model_id', 'policy_id', 'observed_facts_sha256', 'counts', 'processing'})
        self.assertEqual(automatic_classification(self.root, {**self.run, 'recording_pilot_policy': 'uvh26'},
                                                  self.facts), self.unavailable)
        for changes in ({'first_frames': 39}, {'recovery_tracks': 0}, {'recovery_ms': -1}, {'model_load_ms': True}):
            self.write({**payload, 'processing': {**processing, **changes}}, filename=UVH26_QUERY_RECEIPT)
            self.assertEqual(automatic_classification(self.root, self.run, self.facts), self.unavailable)

    def test_uvh26_rejects_rehashed_model_policy_and_evidence_changes(self):
        uvh26 = self.uvh26_payload()
        for changes in ({'model': {**uvh26['model'], 'checkpoint_sha256': 'b' * 64}},
                        {'model': {**uvh26['model'], 'device': 'auto'}},
                        {'policy': {**uvh26['policy'], 'matching': {}}},
                        {'evidence': {**uvh26['evidence'], 'projection_id': 'a' * 64}},
                        {'rows': [uvh26['rows'][0], {**uvh26['rows'][1], 'track_id': self.facts['tracks'][2]['track_id']}]},
                        {'rows': [{**uvh26['rows'][0], 'reason': 'consistent_subtype'}, uvh26['rows'][1]]}):
            with self.subTest(changes=changes):
                self.write({**uvh26, **changes}, filename=UVH26_PILOT_RECEIPT)
                self.assertEqual(classification_snapshot(self.root, self.run, self.facts), (self.unavailable, None))

    def test_v5_checks_exact_revised_policy_and_rejects_mixed_versions(self):
        from study_classification.uvh26_shadow import query_aware_policy

        payload = self.uvh26_payload()
        self.run['recording_pilot_policy'] = 'uvh26_revised_matching'
        self.facts['summary']['observed_frames'] = 40
        processing = {'first_frames': 20, 'recovery_frames': 2, 'recovery_tracks': 1,
                      'model_load_ms': 100, 'first_ms': 120, 'recovery_ms': 30}
        policy = query_aware_policy(production=True, revised=True)
        payload.update(schema_version=5, policy=policy, processing=processing)
        digest = self.write(payload, filename=UVH26_REVISED_RECEIPT)
        result, saved = classification_snapshot(self.root, self.run, self.facts)
        self.assertEqual(saved, digest)
        self.assertEqual(result['policy_id'], 'uvh26_revised_matching_v1')
        self.assertEqual(result['processing'], processing)
        self.assertEqual(result['counts']['UNKNOWN'], 1)
        self.assertEqual(set(result), {'state', 'model_id', 'policy_id', 'observed_facts_sha256', 'counts', 'processing'})
        for sealed in ('uvh26', 'uvh26_query_aware'):
            run = {**self.run, 'recording_pilot_policy': sealed}
            self.assertEqual(automatic_classification(self.root, run, self.facts), self.unavailable)
        for changes in ({'schema_version': 4},
                        {'policy': query_aware_policy(production=True)},
                        {'policy': query_aware_policy(revised=True)},
                        {'policy': {**policy, 'recovery_policy_id': policy['policy_id']}},
                        {'policy': {**policy, 'same_query': {'min_confidence': .64, 'min_margin': .20}}},
                        {'policy': {**policy, 'same_query': {'min_confidence': .65, 'min_margin': .19}}},
                        {'processing': {**processing, 'recovery_frames': 4}}):
            with self.subTest(changes=changes):
                self.write({**payload, **changes}, filename=UVH26_REVISED_RECEIPT)
                self.assertEqual(classification_snapshot(self.root, self.run, self.facts), (self.unavailable, None))
        self.write(payload, filename=UVH26_REVISED_RECEIPT)
        self.write(payload, filename=UVH26_QUERY_RECEIPT)
        self.assertEqual(automatic_classification(self.root, self.run, self.facts), self.unavailable)

    def test_uvh26_counts_preserve_review_guard_as_unknown(self):
        uvh26 = self.uvh26_payload()
        first, second = uvh26['rows']
        for study_class in ('MC', 'HV'):
            with self.subTest(study_class=study_class):
                self.write({**uvh26, 'rows': [{**first, 'study_class': study_class}, second]},
                           filename=UVH26_PILOT_RECEIPT)
                self.assertEqual(classification_snapshot(self.root, self.run, self.facts), (self.unavailable, None))
        for reason in ('motorcycle_family_conflict', 'car_to_heavy_vehicle'):
            with self.subTest(reason=reason):
                self.write({**uvh26, 'rows': [{**first, 'study_class': 'UNKNOWN', 'reason': reason}, second]},
                           filename=UVH26_PILOT_RECEIPT)
                self.assertEqual(automatic_classification(self.root, self.run, self.facts)['counts']['UNKNOWN'], 2)

        self.facts['tracks'][1]['observed_label'] = 'motorcycle'
        motorcycle = {**second, 'study_class': 'MC', 'reason': 'consistent_track_votes'}
        self.write({**uvh26, 'rows': [first, motorcycle]}, filename=UVH26_PILOT_RECEIPT)
        self.assertEqual(automatic_classification(self.root, self.run, self.facts)['counts']['MC'], 1)
        self.write({**uvh26, 'rows': [first, {**motorcycle, 'study_class': 'LV'}]}, filename=UVH26_PILOT_RECEIPT)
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
