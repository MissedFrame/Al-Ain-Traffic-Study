"""Independent numerical oracles over fabricated metadata; no image/model IO."""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID, uuid5

from study_classification.contracts import HASH_FIELDS, JobToken, make_assessment
from dataset_tools.lifecycle import strict_json_object
from validation_tools.evaluation import MAX_INPUT_BYTES, MAX_STRATUM_VALUES, evaluate_document, evaluate_file

CAMERA = '11111111-1111-4111-8111-111111111111'
SESSION = '22222222-2222-4222-8222-222222222222'
BUNDLE = '33333333-3333-4333-8333-333333333333'
OTHER = '44444444-4444-4444-8444-444444444444'
TAXONOMY = 'fabricated-taxonomy-v1'
SOURCE = '2026-11-08T10:00:00Z'


def event(track, revision, *, status='classified', label='car', predicted='LV', **changes):
    provenance = {**{key: str(index + 1) * 64 for index, key in enumerate(HASH_FIELDS)},
                  'engine': 'openvino', 'device': 'CPU', 'precision': 'float32'}
    token = JobToken(camera_id=CAMERA, session_id=SESSION, source_track_id=track,
                     source_frame_id=100, source_occurred_at=SOURCE, bundle_id=BUNDLE,
                     classifier_model_version='fabricated-model-v1', taxonomy_version=TAXONOMY,
                     preprocessing_sha256=provenance['preprocessing_sha256'], observed_label=label,
                     job_id=str(uuid5(UUID(BUNDLE), f'fabricated-track-{track}')))
    probability = None if status != 'classified' else [.1] * 4
    if probability is not None:
        probability[('LV', 'MV', 'HV', 'MC').index(predicted)] = .7
    result = make_assessment(token, revision=revision, status=status, reason='fabricated_example',
                             probabilities=probability, completed_at='2026-11-08T10:00:01Z',
                             provenance=provenance)
    result.update(changes)
    return result


def synthetic_document():
    """Eight imaginary passages, explicitly not a reviewed real-world dataset."""
    classes = ('LV', 'LV', 'MV', 'HV', 'MC', 'MC', 'LV', 'UNRESOLVED')
    truth = [dict(passage_id=f'fabricated-passage-{index}', study_class=label,
                  site_id='fabricated-site', capture_session_id='fabricated-session',
                  camera_id=CAMERA, session_id=SESSION, classifier_input_eligible=index != 5,
                  strata={'lighting': 'day' if index <= 4 else 'night', 'visibility': 'clear'})
             for index, label in enumerate(classes, 1)]
    matches = [dict(passage_id=row['passage_id'], camera_id=CAMERA, session_id=SESSION,
                    source_track_id=index, adjudicated=True)
               for index, row in enumerate(truth, 1) if index != 4]
    assessments = [event(1, 10), event(2, 20, predicted='MV'), event(3, 30, status='unknown'),
                   event(5, 40, status='not_applicable', label='bicycle'),
                   event(6, 50, label='motorcycle', predicted='MC'),
                   event(8, 60, status='review_required'), event(9, 70),
                   event(10, 80, label='person', status='not_applicable'),
                   event(1, 1, status='pending')]
    assessments.append(copy.deepcopy(assessments[0]))
    return dict(schema_version=1, evaluation_id='fabricated-demo-v1', data_kind='synthetic',
                dataset_version='fabricated-data-v1', taxonomy_version=TAXONOMY, split='validation',
                ground_truth=truth, matches=matches, assessments=assessments)


def empty_session(**changes):
    """An explicit fabricated zero-passage inventory, not inferred from events."""
    return {**dict(site_id='fabricated-empty-site', capture_session_id='fabricated-empty-capture',
                   camera_id=CAMERA, session_id=OTHER, adjudicated=True), **changes}


class EvaluationTests(unittest.TestCase):
    def setUp(self):
        self.document = synthetic_document()

    def test_independent_eight_passage_numerical_oracle(self):
        before = copy.deepcopy(self.document)
        report = evaluate_document(self.document)
        self.assertEqual(self.document, before, 'Evaluator must not mutate caller metadata')
        counts = report['input_accounting']
        self.assertEqual((counts['ground_truth_passages'], counts['matched_passages'],
                          counts['missed_passages'], counts['matched_tracks_without_assessment'],
                          counts['unmatched_assessment_tracks'], counts['unmatched_classified_tracks']),
                         (8, 7, 1, 1, 2, 1))
        revisions = report['revision_accounting']
        self.assertEqual([revisions[name] for name in ('input_assessments', 'unique_events',
                         'exact_duplicate_events', 'latest_track_assessments', 'superseded_events')],
                         [10, 9, 1, 8, 1])
        e2e = report['end_to_end']
        self.assertEqual(e2e['confusion_matrix'], [[1, 1, 0, 0], [0, 0, 0, 0],
                                                 [0, 0, 0, 0], [0, 0, 0, 1]])
        self.assertEqual((e2e['scorable_passages'], e2e['unscorable_passages']), (7, 1))
        self.assertEqual(e2e['coverage'], 3 / 8)
        self.assertEqual(e2e['accuracy_on_accepted'], 2 / 3)
        self.assertEqual(e2e['per_class']['LV']['support'], 3)
        self.assertEqual(e2e['per_class']['LV']['precision'], 1 / 2)  # unmatched LV is an FP
        self.assertEqual(e2e['per_class']['LV']['recall'], 1 / 3)
        self.assertEqual(e2e['per_class']['LV']['f1'], 2 / 5)
        self.assertEqual(e2e['per_class']['MC']['recall'], 1 / 2)  # bicycle/N/A remains FN
        self.assertEqual(e2e['per_class']['LV']['coverage'], 2 / 3)
        self.assertEqual(e2e['per_class']['MC']['coverage'], 1 / 2)
        self.assertEqual(e2e['per_class']['MC']['abstention_counts']['not_applicable'], 1)
        self.assertEqual(e2e['per_class']['HV']['abstention_counts']['missed_track'], 1)
        self.assertEqual(sum(map(sum, e2e['confusion_with_abstentions'])), 8)
        self.assertEqual(e2e['confusion_with_abstentions'][4][5], 1)  # unresolved review
        self.assertIsNone(e2e['per_class']['HV']['precision'])
        self.assertEqual(e2e['per_class']['HV']['recall'], 0)
        self.assertAlmostEqual(e2e['macro_f1'], 4 / 15)
        self.assertEqual(e2e['abstention_counts'], dict(unknown=1, review_required=1,
                         pending=0, error=0, not_applicable=1, missed_track=1, missing_assessment=1))
        conditional = report['classifier_conditional']
        self.assertEqual(conditional['denominator_passages'], 6)
        self.assertEqual(conditional['coverage'], 1 / 2)
        self.assertEqual(conditional['per_class']['LV']['precision'], 1)
        self.assertEqual(conditional['per_class']['LV']['recall'], 1 / 3)
        self.assertIsNone(conditional['macro_f1'])
        self.assertEqual(conditional['observed_classes_macro_f1'], 1 / 2)
        self.assertEqual(report['unresolved_truth']['passages'], 1)
        self.assertTrue(report['unresolved_truth']['release_blocked'])
        self.assertEqual(report['strata']['lighting']['day']['end_to_end']['denominator_passages'], 4)
        self.assertEqual(report['strata']['lighting']['night']['end_to_end']['denominator_passages'], 4)
        self.assertEqual(report['strata']['site_id']['fabricated-site']['end_to_end']['per_class']['LV']['precision'], 1 / 2)
        for flag in ('project_acceptance_evaluated', 'release_approved', 'activated', 'data_kind_verified'):
            self.assertIs(report[flag], False)
        self.assertEqual(report['uncertainty_method'], 'uncertainty_not_computed')

    def test_published_synthetic_example_matches_numerical_fixture(self):
        path = Path(__file__).resolve().parents[2] / 'config/validation/passage-evaluation.example.json'
        report = evaluate_file(path)
        expected = evaluate_document(synthetic_document())
        self.assertEqual({key: value for key, value in report.items() if key != 'input_sha256'}, expected)

    def test_replay_order_does_not_select_oldest_or_double_count_duplicates(self):
        expected = evaluate_document(self.document)
        self.document['assessments'].reverse()
        self.document['ground_truth'].reverse()
        self.document['matches'].reverse()
        self.assertEqual(evaluate_document(self.document), expected)

    def test_revision_scope_is_producer_session_not_per_track(self):
        # Different tracks cannot reuse a session-wide revision, even with valid new event ids.
        self.document['assessments'][1] = event(2, 10, predicted='MV')
        with self.assertRaisesRegex(ValueError, 'producer revision conflict'):
            evaluate_document(self.document)

    def test_exact_track_key_and_revision_are_scoped_to_camera_session(self):
        truth = self.document['ground_truth'][0]
        second_truth = {**copy.deepcopy(truth), 'passage_id': 'fabricated-other-passage',
                        'session_id': OTHER, 'capture_session_id': 'fabricated-other-session'}
        second_event = event(1, 10, predicted='HV')
        second_event.update(session_id=OTHER, job_id=OTHER,
                            event_id=str(uuid5(UUID(OTHER), '10')))
        second_match = dict(passage_id=second_truth['passage_id'], camera_id=CAMERA,
                            session_id=OTHER, source_track_id=1, adjudicated=True)
        self.document.update(ground_truth=[truth, second_truth], assessments=[event(1, 10), second_event],
                             matches=[self.document['matches'][0], second_match])
        result = evaluate_document(self.document)
        self.assertEqual(result['revision_accounting']['latest_track_assessments'], 2)
        self.assertEqual(result['end_to_end']['confusion_matrix'][0], [1, 0, 1, 0])
        self.assertEqual(len(result['provenance_contexts']), 2)
        second_event['provenance']['taxonomy_sha256'] = 'a' * 64
        with self.assertRaisesRegex(ValueError, 'conflicting taxonomy hashes'):
            evaluate_document(self.document)

    def test_changed_payload_same_event_id_fails_entire_snapshot(self):
        self.document['assessments'][-1]['reason'] = 'changed_payload'
        with self.assertRaisesRegex(ValueError, 'changed payload'):
            evaluate_document(self.document)

    def test_same_track_same_revision_different_job_also_conflicts(self):
        extra = event(1, 10)
        extra['job_id'] = OTHER
        extra['event_id'] = str(uuid5(UUID(OTHER), '10'))
        self.document['assessments'].append(extra)
        with self.assertRaisesRegex(ValueError, 'producer revision conflict'):
            evaluate_document(self.document)

    def test_actual_p4_validator_rejects_fabricated_identity_or_probability(self):
        mutations = [('event_id', OTHER), ('source_track_id', True), ('probabilities', [0, 0, 0, 0]),
                     ('confidence', True), ('assessment_revision', 0), ('camera_id', 'CAMERA'),
                     ('study_class', 'HV')]
        for field, value in mutations:
            with self.subTest(field=field):
                document = synthetic_document()
                document['assessments'][0][field] = value
                with self.assertRaises(ValueError):
                    evaluate_document(document)

    def test_mixed_immutable_context_and_taxonomy_fail(self):
        for field, value in (('bundle_id', OTHER), ('classifier_model_version', 'another'),
                             ('taxonomy_version', 'another')):
            with self.subTest(field=field):
                document = synthetic_document()
                document['assessments'][1][field] = value
                with self.assertRaises(ValueError):
                    evaluate_document(document)
        self.document['assessments'][1]['provenance']['classifier_sha256'] = 'a' * 64
        with self.assertRaisesRegex(ValueError, 'Mixed immutable'):
            evaluate_document(self.document)

    def test_duplicate_or_ambiguous_passages_and_matches_rejected(self):
        for target in ('ground_truth', 'matches'):
            with self.subTest(target=target):
                document = synthetic_document()
                document[target].append(copy.deepcopy(document[target][0]))
                with self.assertRaises(ValueError):
                    evaluate_document(document)
        self.document['matches'][1]['source_track_id'] = 1
        with self.assertRaisesRegex(ValueError, 'one-to-one'):
            evaluate_document(self.document)

    def test_match_camera_session_and_adjudication_required(self):
        for field, value in (('session_id', OTHER), ('camera_id', OTHER),
                             ('passage_id', 'absent'), ('adjudicated', False), ('adjudicated', 1)):
            with self.subTest(field=field, value=value):
                document = synthetic_document()
                document['matches'][0][field] = value
                with self.assertRaises(ValueError):
                    evaluate_document(document)

    def test_out_of_inventory_assessments_and_conflicting_session_metadata_fail(self):
        self.document['assessments'][1]['session_id'] = OTHER
        with self.assertRaisesRegex(ValueError, 'outside the truth inventory'):
            evaluate_document(self.document)
        self.document = synthetic_document()
        self.document['ground_truth'][1]['site_id'] = 'another-site'
        with self.assertRaisesRegex(ValueError, 'conflicting site'):
            evaluate_document(self.document)

    def test_pending_error_unknown_and_review_remain_in_denominator(self):
        for status in ('pending', 'error', 'unknown', 'review_required'):
            with self.subTest(status=status):
                document = synthetic_document()
                document['assessments'] = [event(1, 99, status=status)]
                result = evaluate_document(document)
                self.assertEqual(result['end_to_end']['denominator_passages'], 8)
                self.assertEqual(result['end_to_end']['abstention_counts'][status], 1)
                self.assertEqual(result['end_to_end']['abstention_counts']['missing_assessment'], 6)
                self.assertEqual(result['end_to_end']['coverage'], 0)
                self.assertIsNone(result['end_to_end']['accuracy_on_accepted'])

    def test_unresolved_accepted_prediction_is_explicitly_unscored(self):
        self.document['assessments'][5] = event(8, 60, predicted='HV')
        result = evaluate_document(self.document)['end_to_end']
        self.assertEqual(result['accepted_passages'], 4)
        self.assertEqual(result['accepted_scorable_passages'], 3)
        self.assertEqual(result['per_class']['HV']['unscorable_predictions'], 1)
        self.assertEqual(result['coverage'], 1 / 2)
        self.assertEqual(result['accuracy_on_accepted'], 2 / 3)

    def test_eligibility_is_reviewed_input_and_not_inferred_from_predictions(self):
        self.document['ground_truth'][0]['classifier_input_eligible'] = False
        result = evaluate_document(self.document)
        self.assertEqual(result['end_to_end']['coverage'], 3 / 8)
        self.assertEqual(result['classifier_conditional']['denominator_passages'], 5)
        self.assertEqual(result['classifier_conditional']['coverage'], 2 / 5)

    def test_empty_snapshot_and_absent_classes_have_null_ratios(self):
        self.document.update(ground_truth=[], matches=[], assessments=[],
                             adjudicated_empty_sessions=[empty_session()])
        result = evaluate_document(self.document)
        for metrics in (result['end_to_end'], result['classifier_conditional']):
            for field in ('coverage', 'accuracy_on_accepted', 'macro_f1', 'observed_classes_macro_f1'):
                self.assertIsNone(metrics[field])
            self.assertEqual(metrics['macro_f1_classes'], [])
            for row in metrics['per_class'].values():
                for field in ('precision', 'recall', 'f1'):
                    self.assertIsNone(row[field])

    def test_false_positive_only_session_preserves_zero_ground_truth_denominator(self):
        extra = event(9, 70, session_id=OTHER)
        self.document.update(ground_truth=[], matches=[], assessments=[extra],
                             adjudicated_empty_sessions=[empty_session()])
        result = evaluate_document(self.document)
        self.assertEqual(result['input_accounting']['ground_truth_passages'], 0)
        self.assertEqual(result['input_accounting']['adjudicated_empty_sessions'], 1)
        self.assertEqual(result['input_accounting']['unmatched_classified_tracks'], 1)
        metrics = result['end_to_end']
        self.assertEqual(metrics['denominator_passages'], 0)
        self.assertIsNone(metrics['coverage'])
        self.assertIsNone(metrics['accuracy_on_accepted'])
        self.assertEqual(metrics['per_class']['LV']['precision'], 0)
        self.assertIsNone(metrics['per_class']['LV']['recall'])
        self.assertEqual(metrics['per_class']['LV']['f1'], 0)
        self.assertEqual(metrics['observed_classes_macro_f1'], 0)
        self.assertIsNone(metrics['macro_f1'])
        self.assertEqual(result['classifier_conditional']['denominator_passages'], 0)
        self.assertEqual(result['evaluation_scope'][0]['inventory_kind'], 'adjudicated_empty_session')
        for field, value in (('site_id', 'fabricated-empty-site'),
                              ('capture_session_id', 'fabricated-empty-capture')):
            bucket = result['strata'][field][value]['end_to_end']
            self.assertEqual(bucket['unmatched_classified_predictions'], 1)
            self.assertEqual(bucket['denominator_passages'], 0)
            self.assertEqual(bucket['per_class']['LV']['precision'], 0)
        for field in ('lighting', 'visibility', 'distance', 'viewpoint', 'occlusion', 'density'):
            self.assertEqual(result['strata'][field], {})
        self.assertIs(result['project_acceptance_evaluated'], False)
        self.assertIs(result['release_approved'], False)

    def test_mixed_positive_and_empty_session_extra_is_scoped_without_invented_truth(self):
        baseline = evaluate_document(self.document)
        self.document['adjudicated_empty_sessions'] = [empty_session()]
        self.document['assessments'].append(event(11, 99, session_id=OTHER))
        result = evaluate_document(self.document)
        self.assertEqual(result['end_to_end']['denominator_passages'], 8)
        self.assertEqual(result['end_to_end']['coverage'], 3 / 8)
        self.assertEqual(result['end_to_end']['per_class']['LV']['precision'], 1 / 3)
        self.assertEqual(result['end_to_end']['per_class']['LV']['false_positives'], 2)
        self.assertEqual(result['classifier_conditional'], baseline['classifier_conditional'])
        self.assertEqual(result['strata']['site_id']['fabricated-site'],
                         baseline['strata']['site_id']['fabricated-site'])
        self.assertEqual(result['strata']['capture_session_id']['fabricated-session'],
                         baseline['strata']['capture_session_id']['fabricated-session'])
        self.assertEqual(result['strata']['site_id']['fabricated-empty-site']['end_to_end']['per_class']['LV']['precision'], 0)
        self.assertEqual(result['strata']['lighting'], baseline['strata']['lighting'])

    def test_zero_passage_input_requires_explicit_nonempty_inventory(self):
        self.document.update(ground_truth=[], matches=[], assessments=[])
        for declared in (None, []):
            if declared is not None:
                self.document['adjudicated_empty_sessions'] = declared
            with self.assertRaisesRegex(ValueError, 'requires explicit'):
                evaluate_document(self.document)

    def test_empty_session_inventory_rejects_bad_types_identity_adjudication_or_overlap(self):
        cases = [None, {}, [empty_session(adjudicated=False)], [empty_session(adjudicated=1)],
                 [empty_session(session_id='not-a-uuid')], [empty_session(camera_id=1)],
                 [empty_session(site_id='../escape')], [empty_session(capture_session_id=True)],
                 [dict(empty_session(), extra='unexpected')],
                 [empty_session(), empty_session()],
                 [empty_session(), empty_session(site_id='contradictory-site')],
                 [empty_session(session_id=SESSION)]]
        for declared in cases:
            with self.subTest(declared=declared):
                document = synthetic_document()
                document['adjudicated_empty_sessions'] = declared
                with self.assertRaises(ValueError):
                    evaluate_document(document)

    def test_declared_empty_scope_without_events_remains_visible_and_bounded(self):
        self.document['adjudicated_empty_sessions'] = [empty_session()]
        result = evaluate_document(self.document)
        self.assertEqual(result['strata']['site_id']['fabricated-empty-site']['end_to_end']['denominator_passages'], 0)
        self.assertIsNone(result['strata']['site_id']['fabricated-empty-site']['end_to_end']['coverage'])
        # Empty scopes share the original site's 64-value report-size bound.
        self.document['adjudicated_empty_sessions'] = [
            empty_session(site_id=f'empty-site-{index}', session_id=str(uuid5(UUID(OTHER), str(index))))
            for index in range(MAX_STRATUM_VALUES)]
        with self.assertRaisesRegex(ValueError, 'stratum bound'):
            evaluate_document(self.document)

    def test_stratum_cardinality_is_bounded_without_silent_truncation(self):
        template = self.document['ground_truth'][0]
        self.document.update(matches=[], assessments=[])
        self.document['ground_truth'] = [dict(copy.deepcopy(template), passage_id=f'p-{index}',
                                           strata={'visibility': f'value-{index}'})
                                        for index in range(MAX_STRATUM_VALUES + 1)]
        with self.assertRaisesRegex(ValueError, 'stratum bound'):
            evaluate_document(self.document)

    def test_real_data_kind_is_only_an_input_assertion(self):
        self.document['data_kind'] = 'real'
        result = evaluate_document(self.document)
        self.assertEqual(result['data_kind'], 'real')
        self.assertIs(result['data_kind_verified'], False)
        self.assertIs(result['release_approved'], False)

    def test_strict_types_fields_bounds_and_nonfinite_values(self):
        cases = [(('schema_version',), True), (('data_kind',), 'certified'), (('split',), 'train'),
                 (('ground_truth',), {}), (('evaluation_id',), '../escape'),
                 (('ground_truth', 0, 'classifier_input_eligible'), 1),
                 (('ground_truth', 0, 'study_class'), 'UNKNOWN'),
                 (('ground_truth', 0, 'strata'), {'unbounded-new-field': 'value'}),
                 (('ground_truth', 0, 'strata'), {'lighting': 'a' * 65}),
                 (('assessments', 0, 'confidence'), float('nan'))]
        for keys, value in cases:
            with self.subTest(keys=keys):
                document = synthetic_document()
                target = document
                for key in keys[:-1]:
                    target = target[key]
                target[keys[-1]] = value
                with self.assertRaises(ValueError):
                    evaluate_document(document)
        self.document['extra'] = 'unexpected'
        with self.assertRaises(ValueError):
            evaluate_document(self.document)
        with self.assertRaisesRegex(ValueError, '2 MiB'):
            evaluate_document({**synthetic_document(), 'evaluation_id': 'a' * MAX_INPUT_BYTES})

    def test_file_hash_strict_json_and_size_bound(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'input.json'
            data = json.dumps(self.document).encode()
            path.write_bytes(data)
            result = evaluate_file(path)
            self.assertEqual(result['input_sha256'], hashlib.sha256(data).hexdigest())
            self.assertEqual(path.read_bytes(), data)
            for invalid in (b'{"schema_version":1,"schema_version":1}', b'{"x":NaN}', b'{"x":1e999}', b'[]'):
                path.write_bytes(invalid)
                with self.assertRaises(ValueError):
                    evaluate_file(path)
            path.write_bytes(b' ' * (MAX_INPUT_BYTES + 1))
            with self.assertRaisesRegex(ValueError, '2 MiB'):
                evaluate_file(path)

    def test_file_mutation_hash_mismatch_fails(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'input.json'
            path.write_text(json.dumps(self.document), encoding='utf-8')
            with patch('validation_tools.evaluation.file_sha256', side_effect=['a' * 64, 'b' * 64]):
                with self.assertRaisesRegex(ValueError, 'changed while'):
                    evaluate_file(path)

    def test_actual_input_mutation_after_parse_is_detected(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'input.json'
            path.write_text(json.dumps(self.document), encoding='utf-8')

            def parse_then_mutate(candidate):
                result = strict_json_object(candidate)
                with candidate.open('ab') as stream:
                    stream.write(b'\n')
                return result

            with patch('validation_tools.evaluation.strict_json_object', side_effect=parse_then_mutate):
                with self.assertRaisesRegex(ValueError, 'changed while'):
                    evaluate_file(path)

    def test_input_symlinks_are_rejected_where_available(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'input.json'
            path.write_text(json.dumps(self.document), encoding='utf-8')
            alias = Path(temporary) / 'alias.json'
            try:
                alias.symlink_to(path)
            except OSError:
                self.skipTest('Symlink creation unavailable in this environment')
            with self.assertRaisesRegex(ValueError, 'symlink|reparse'):
                evaluate_file(alias)


if __name__ == '__main__':
    unittest.main()
