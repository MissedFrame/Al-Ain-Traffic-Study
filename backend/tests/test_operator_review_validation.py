"""Public review-request validation without a database or application lifecycle."""
import copy
import unittest
from uuid import UUID

from traffic_api.operator_reviews import validate_review_request, ReviewError, ReviewScope


def request(**changes):
    value = {'schema_version': 1, 'operation_id': '01234567-89ab-4cde-8fab-0123456789ab',
        'expected_revision': 0, 'target_identity_sha256': 'a'*64, 'study_class': 'LV',
        'actor': 'Synthetic review fixture', 'entry_origin': 'synthetic_fixture',
        'reason': 'Deterministic validation only; no field or model approval'}
    value.update(changes)
    return value


class OperatorReviewValidationTests(unittest.TestCase):
    def invalid(self, value):
        before = copy.deepcopy(value)
        with self.assertRaises(ReviewError) as caught:
            validate_review_request(value)
        self.assertEqual((caught.exception.status_code, caught.exception.code), (422, 'invalid_review_request'))
        self.assertEqual(value, before)

    def test_four_classes_and_explicit_unresolved_return_owned_values_without_mutation(self):
        for classification in ('LV', 'MV', 'HV', 'MC', None):
            with self.subTest(classification=classification):
                value = request(study_class=classification)
                before = copy.deepcopy(value)
                validated = validate_review_request(value)
                self.assertEqual(validated, before)
                self.assertIsNot(validated, value)
                validated['reason'] = 'Changed return object'
                self.assertEqual(value, before)

    def test_origins_are_explicit_and_automated_attribution_cannot_claim_a_person(self):
        for origin in ('operator_entry', 'synthetic_fixture'):
            value = request(entry_origin=origin)
            self.assertEqual(validate_review_request(value)['entry_origin'], origin)
        value = request(entry_origin='automated_walkthrough', actor='Automated prototype walkthrough')
        self.assertEqual(validate_review_request(value), value)
        for actor in ('Dare', 'Human validated', 'automated prototype walkthrough'):
            self.invalid(request(entry_origin='automated_walkthrough', actor=actor))
        for origin in (None, True, 'model', 'automated', 'operator'):
            self.invalid(request(entry_origin=origin))

    def test_exact_fields_block_server_identity_confidence_and_approval_mass_assignment(self):
        for extra in ('reviewer', 'confidence', 'field_accepted', 'test_only', 'recorded_at',
                      'track_id', 'camera_id', 'session_id', 'review_revision', 'status', 'observed_label'):
            with self.subTest(extra=extra):
                self.invalid(request(**{extra: True}))
        for key in request():
            value = request(); del value[key]
            with self.subTest(missing=key): self.invalid(value)
        for value in (None, [], 'not an object', True): self.invalid(value)

    def test_versions_revisions_uuid_hash_and_class_types_are_strict(self):
        for revision in (0, 2**63-2):
            self.assertEqual(validate_review_request(request(expected_revision=revision))['expected_revision'], revision)
        for revision in (-1, 2**63-1, True, 0.0, '0', None):
            self.invalid(request(expected_revision=revision))
        for version in (True, 0, 2, '1'): self.invalid(request(schema_version=version))
        operation = request()['operation_id']
        for value in (operation.upper(), UUID(operation), 'bad', '', None):
            self.invalid(request(operation_id=value))
        for value in ('A'*64, 'a'*63, 'g'*64, None, True):
            self.invalid(request(target_identity_sha256=value))
        for value in ('car', 'UNKNOWN', 'lv', '', True, [], {}):
            self.invalid(request(study_class=value))

    def test_text_limits_are_bounded_without_truncation_or_fabricated_confidence(self):
        value = request(actor='A'*120, reason='R'*1024)
        self.assertEqual(validate_review_request(value), value)
        for key, invalid in [('actor', ''), ('actor', ' '*4), ('actor', 'A'*121),
                             ('actor', 'A\nB'), ('actor', '\x00'), ('actor', '\ud800'),
                             ('reason', ''), ('reason', ' '*4), ('reason', 'R'*1025),
                             ('reason', '\x00'), ('reason', '\ud800')]:
            with self.subTest(key=key, value=repr(invalid)):
                self.invalid(request(**{key: invalid}))

    def test_scope_is_an_owned_explicit_uuid_boundary_not_numeric_track_ids(self):
        camera, session = UUID(int=1), UUID(int=2)
        scope = ReviewScope(frozenset({camera}), frozenset({session}))
        self.assertEqual(scope.camera_ids, frozenset({camera}))
        self.assertEqual(scope.session_ids, frozenset({session}))
        # Empty UUID sets construct a deny-all boundary; the service must return404.
        self.assertEqual(ReviewScope(frozenset(), frozenset()).camera_ids, frozenset())
        for cameras, sessions in (({camera}, frozenset({session})),
                                  (frozenset({str(camera)}), frozenset({session})),
                                  (frozenset({camera}), frozenset({None}))):
            with self.subTest(cameras=cameras, sessions=sessions), self.assertRaises(ValueError):
                ReviewScope(cameras, sessions)


if __name__ == '__main__':
    unittest.main()
