"""Synthetic offline contract/bundle tests; no camera, model or network access."""
from __future__ import annotations

import copy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

from study_classification.bundle import (
    ASSETS, OFFLINE_TRACKER_CONFIG, load_bundle, load_pointer, select_pointer, tracker_config_sha256,
)
from study_classification.contracts import (
    HASH_FIELDS, MAX_ASSESSMENT_BYTES, JobToken, make_assessment,
    validate_assessment, validate_provenance,
)


CAMERA = '11111111-1111-4111-8111-111111111111'
SESSION = '22222222-2222-4222-8222-222222222222'
BUNDLE = '33333333-3333-4333-8333-333333333333'
JOB = '44444444-4444-4444-8444-444444444444'
OTHER = '55555555-5555-4555-8555-555555555555'
SOURCE_TIME = '2026-11-08T10:00:00Z'
COMPLETED_TIME = '2026-11-08T10:00:01Z'


def provenance():
    return {**{key: str(index + 1) * 64 for index, key in enumerate(HASH_FIELDS)},
            'engine': 'openvino', 'device': 'CPU', 'precision': 'float32'}


def token(**changes):
    values = dict(camera_id=CAMERA, session_id=SESSION, source_track_id=7,
        source_frame_id=100, source_occurred_at=SOURCE_TIME, bundle_id=BUNDLE,
        classifier_model_version='synthetic-v1', taxonomy_version='synthetic-taxonomy-v1',
        preprocessing_sha256=provenance()['preprocessing_sha256'],
        observed_label='car', job_id=JOB)
    return JobToken(**{**values, **changes})


def assessment(**changes):
    options = dict(revision=1, status='classified', reason='sufficient_evidence',
        probabilities=[.7, .1, .1, .1], completed_at=COMPLETED_TIME,
        inference_ms=12.5, provenance=provenance())
    return make_assessment(token(), **{**options, **changes})


def evidence(count):
    return [{'source_frame_id': index, 'source_occurred_at': SOURCE_TIME,
             'quality_reason': 'synthetic_quality_pass'} for index in range(count)]


class JobTokenTests(unittest.TestCase):
    def test_identity_preserves_numeric_session_scoped_source_track(self):
        original = token()
        self.assertEqual(original.track_key, (CAMERA, SESSION, 7))
        self.assertIs(type(original.source_track_id), int)
        self.assertNotEqual(original.track_key, replace(original, session_id=OTHER).track_key)
        self.assertEqual(original.observed_label, 'car')

    def test_rejects_noncanonical_uuid_and_nonnumeric_or_unbounded_identity(self):
        cases = [('camera_id', CAMERA.replace('-', '')), ('session_id', 'session-1'),
                 ('bundle_id', 'not-a-uuid'),
                 ('job_id', 'AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA'),
                 ('source_track_id', True), ('source_track_id', '7'),
                 ('source_track_id', 0), ('source_track_id', 2**53),
                 ('source_frame_id', -1), ('source_frame_id', 1.5)]
        for field, value in cases:
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                token(**{field: value})

    def test_rejects_local_time_unknown_labels_and_unbounded_versions(self):
        cases = [('source_occurred_at', '2026-11-08T10:00:00'),
                 ('source_occurred_at', '2026-11-08T10:00:00+04:00'),
                 ('observed_label', 'MC'), ('classifier_model_version', '../model'),
                 ('taxonomy_version', 'x' * 129), ('preprocessing_sha256', 'a' * 63)]
        for field, value in cases:
            with self.subTest(field=field), self.assertRaises(ValueError):
                token(**{field: value})


class AssessmentContractTests(unittest.TestCase):
    def test_class_order_derives_top_class_and_preserves_generic_context(self):
        for index, label in enumerate(('LV', 'MV', 'HV', 'MC')):
            vector = [.1] * 4
            vector[index] = .7
            value = assessment(probabilities=vector)
            self.assertEqual(value['study_class'], label)
            self.assertEqual(value['class_order'], ['LV', 'MV', 'HV', 'MC'])
            self.assertEqual(value['confidence'], .7)
            self.assertEqual(value['observed_label'], 'car')
            self.assertEqual(value['source_track_id'], 7)
            self.assertEqual(value['occurred_at'], SOURCE_TIME)
            self.assertEqual(value['source_occurred_at'], SOURCE_TIME)
            self.assertEqual(value['completed_at'], COMPLETED_TIME)

    def test_only_classified_status_can_carry_a_study_class(self):
        for status in ('pending', 'unknown', 'review_required', 'error'):
            for vector in (None, [.7, .1, .1, .1]):
                with self.subTest(status=status, vector=vector):
                    value = assessment(status=status, probabilities=vector)
                    self.assertIsNone(value['study_class'])
                    forged = copy.deepcopy(value)
                    forged['study_class'] = 'LV'
                    with self.assertRaises(ValueError):
                        validate_assessment(forged)
        with self.assertRaises(ValueError):
            assessment(probabilities=None)
        for status in ('CLASSIFIED', '', 'failed'):
            with self.subTest(status=status), self.assertRaises(ValueError):
                assessment(status=status)

    def test_person_and_bicycle_require_not_applicable_with_null_inference(self):
        for label in ('person', 'bicycle'):
            source = token(observed_label=label)
            value = make_assessment(source, revision=1, status='not_applicable',
                reason='outside_study', completed_at=COMPLETED_TIME, provenance=provenance())
            self.assertIsNone(value['study_class'])
            self.assertIsNone(value['probabilities'])
            self.assertIsNone(value['confidence'])
            self.assertEqual(value['observed_label'], label)
            for status, vector in (('classified', [.7, .1, .1, .1]),
                                   ('pending', None), ('not_applicable', [.7, .1, .1, .1])):
                with self.subTest(label=label, status=status), self.assertRaises(ValueError):
                    make_assessment(source, revision=1, status=status, reason='outside_study',
                        probabilities=vector, completed_at=COMPLETED_TIME, provenance=provenance())
        with self.assertRaises(ValueError):
            assessment(status='not_applicable', probabilities=None)
        motorcycle = make_assessment(token(observed_label='motorcycle'), revision=1,
            status='classified', reason='sufficient_evidence', probabilities=[0, 0, 0, 1],
            completed_at=COMPLETED_TIME, provenance=provenance())
        self.assertEqual(motorcycle['study_class'], 'MC')

    def test_replay_identity_is_deterministic_and_revisions_are_distinct(self):
        first = assessment()
        self.assertEqual(assessment(), first)
        self.assertEqual(validate_assessment(json.loads(json.dumps(first))), first)
        later = assessment(revision=2)
        self.assertNotEqual(first['event_id'], later['event_id'])
        self.assertEqual(first['job_id'], later['job_id'])
        self.assertEqual(first['source_track_id'], later['source_track_id'])
        wrong = copy.deepcopy(first)
        wrong['event_id'] = later['event_id']
        with self.assertRaisesRegex(ValueError, 'job/revision'):
            validate_assessment(wrong)
        for revision in (True, 0, -1, 1.0):
            with self.subTest(revision=revision), self.assertRaises(ValueError):
                assessment(revision=revision)

    def test_expected_camera_session_and_bundle_reject_stale_identity(self):
        value = assessment()
        self.assertEqual(validate_assessment(value, expected_camera=CAMERA,
            expected_session=SESSION, expected_bundle=BUNDLE), value)
        for name in ('expected_camera', 'expected_session', 'expected_bundle'):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'another camera/session/bundle'):
                validate_assessment(value, **{name: OTHER})

    def test_malformed_or_nonfinite_probabilities_never_publish_a_class(self):
        vectors = ([1, 0, 0], [1, 0, 0, 0, 0], [.2] * 4,
                   [1.1, -.1, 0, 0], [float('nan'), 0, 0, 1],
                   [float('inf'), 0, 0, 0], [True, 0, 0, 0], ['1', 0, 0, 0])
        for vector in vectors:
            with self.subTest(vector=vector), self.assertRaises(ValueError):
                assessment(probabilities=vector)
        for field, replacement in (('confidence', .6), ('study_class', 'HV'),
                                   ('class_order', ['MC', 'HV', 'MV', 'LV'])):
            value = assessment()
            value[field] = replacement
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate_assessment(value)

    def test_boolean_is_not_a_numeric_top_class_confidence(self):
        value = assessment(probabilities=[1, 0, 0, 0])
        value['confidence'] = True
        with self.assertRaises(ValueError):
            validate_assessment(value)

    def test_completion_and_duration_do_not_replace_source_event_time(self):
        for changes in ({'occurred_at': COMPLETED_TIME},
                        {'completed_at': '2026-11-08T09:59:59Z'},
                        {'completed_at': '2026-11-08T14:00:01+04:00'},
                        {'inference_ms': -1}, {'inference_ms': float('nan')},
                        {'inference_ms': float('inf')}, {'inference_ms': True}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_assessment({**assessment(), **changes})

    def test_evidence_is_bounded_unique_metadata_and_returned_without_aliases(self):
        refs = evidence(5)
        value = assessment(evidence=refs)
        self.assertEqual(value['evidence_count'], 5)
        refs[0]['quality_reason'] = 'changed_after_creation'
        self.assertEqual(value['evidence'][0]['quality_reason'], 'synthetic_quality_pass')
        validated = validate_assessment(value)
        validated['evidence'][0]['quality_reason'] = 'changed_after_validation'
        self.assertEqual(value['evidence'][0]['quality_reason'], 'synthetic_quality_pass')
        for refs in (evidence(6), [evidence(1)[0]] * 2,
                     [{**evidence(1)[0], 'image_path': 'synthetic.jpg'}],
                     [{**evidence(1)[0], 'quality_reason': 'x' * 129}]):
            with self.subTest(refs=refs), self.assertRaises(ValueError):
                assessment(evidence=refs)
        value['evidence_count'] = 4
        with self.assertRaises(ValueError):
            validate_assessment(value)

    def test_wire_payload_is_metadata_only_and_rejects_oversized_content(self):
        value = assessment(evidence=evidence(5))
        self.assertEqual(MAX_ASSESSMENT_BYTES, 32 * 1024)
        self.assertLessEqual(len(json.dumps(value, separators=(',', ':')).encode()), 32 * 1024)
        for field in ('image', 'image_path', 'crop', 'tensor', 'image_base64'):
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate_assessment({**value, field: 'synthetic-image-bytes'})
        # Legal field limits are tighter than the envelope limit; oversized text
        # must still fail closed rather than getting truncated into valid metadata.
        for changes in ({'reason': 'x' * (32 * 1024)},
                        {'image_base64': 'x' * (32 * 1024)}):
            oversized = {**value, **changes}
            self.assertGreater(len(json.dumps(oversized).encode()), 32 * 1024)
            with self.assertRaises(ValueError):
                validate_assessment(oversized)

    def test_schema_and_required_metadata_are_strict(self):
        for field in ('schema_version', 'job_id', 'provenance', 'class_order'):
            value = assessment()
            del value[field]
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate_assessment(value)
        for changes in ({'schema_version': True}, {'schema_version': 2}, {'type': 'frame'}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_assessment({**assessment(), **changes})


class ProvenanceTests(unittest.TestCase):
    def test_all_six_component_hashes_are_required_and_returned_as_a_copy(self):
        original = provenance()
        validated = validate_provenance(original)
        self.assertEqual(validated, original)
        self.assertIsNot(validated, original)
        for field in HASH_FIELDS:
            missing = provenance()
            del missing[field]
            with self.subTest(field=field, case='missing'), self.assertRaises(ValueError):
                validate_provenance(missing)
            for bad in ('', 'a' * 63, 'A' * 64, 'z' * 64):
                with self.subTest(field=field, case=bad), self.assertRaises(ValueError):
                    validate_provenance({**provenance(), field: bad})

    def test_cpu_openvino_fp32_is_required_without_provider_fallback(self):
        for field, value in (('engine', 'onnxruntime'), ('device', 'GPU'),
                             ('device', 'AUTO'), ('precision', 'float16')):
            with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, 'CPU FP32'):
                validate_provenance({**provenance(), field: value})
        with self.assertRaises(ValueError):
            validate_provenance({**provenance(), 'cuda': True})

    def test_event_preprocessing_hash_must_match_composite_provenance(self):
        value = assessment()
        value['preprocessing_sha256'] = 'f' * 64
        with self.assertRaisesRegex(ValueError, 'Preprocessing hash'):
            validate_assessment(value)


class BundleTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='synthetic-bundle-test-only-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path, self.manifest = self.create_bundle('candidate-a', BUNDLE)

    @staticmethod
    def digest(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def create_bundle(self, directory, bundle_id):
        """Fabricated attestation data exercises validation, never model readiness."""
        root = self.root / directory
        root.mkdir()
        fixture_assets = {
            'detector': b'SYNTHETIC DETECTOR BYTES - NOT A MODEL',
            'classifier': b'SYNTHETIC CLASSIFIER BYTES - NOT AN ONNX GRAPH',
            'tracker': {'algorithm': 'motion_v1', 'max_lost_seconds': 1.5,
                'min_hits': 3, 'input_size': 640, 'detection_profile': 'standard'},
            'taxonomy': {'version': 'synthetic-taxonomy-v1',
                'classes': [{'code': label} for label in ('LV', 'MV', 'HV', 'MC')]},
            'preprocessing': {'input_size': 224, 'margin': .1, 'pad_value': 114,
                'frame_cache_bytes': 0, 'version': 1, 'color_input': 'BGR',
                'color_model': 'RGB', 'layout': 'CHW', 'dtype': 'float32',
                'value_scale': 'divide_by_255', 'normalization_mean': [0, 0, 0],
                'normalization_std': [1, 1, 1],
                'resize': 'aspect_preserving_centered_letterbox',
                'interpolation': 'opencv_INTER_LINEAR',
                'bbox_rounding': 'floor_min_ceil_max_after_margin_and_clip',
                'augmentation': 'none', 'center_crop': False},
            'calibration': {'class_order': ['LV', 'MV', 'HV', 'MC'],
                'method': 'validated_rejection', 'project_acceptance_evaluated': True,
                'threshold': .9},
            'model_card': {'selected_for_release': True, 'status': 'approved',
                'class_order': ['LV', 'MV', 'HV', 'MC'],
                'taxonomy_version': 'synthetic-taxonomy-v1'},
            'validation': {'real_data_validated': True, 'parity_passed': True,
                'project_acceptance_evaluated': True,
                'approved_by': 'FABRICATED UNIT TEST METADATA ONLY',
                'approved_at': '2020-01-01T00:00:00Z'},
        }
        assets = {}
        for name, content in fixture_assets.items():
            # Base files precede attestations; validation also binds the final
            # calibration bytes. No attestation includes its own file hash.
            if name in ('calibration', 'model_card'):
                content['classifier_sha256'] = assets['classifier']['sha256']
            if name == 'model_card':
                content['preprocessing_sha256'] = assets['preprocessing']['sha256']
            if name == 'validation':
                content.update({asset + '_sha256': assets[asset]['sha256']
                    for asset in ('classifier', 'preprocessing', 'taxonomy', 'calibration')})
            path = root / (name + ('.bin' if isinstance(content, bytes) else '.json'))
            path.write_bytes(content if isinstance(content, bytes) else
                json.dumps(content, sort_keys=True, allow_nan=False).encode())
            assets[name] = {'path': path.name, 'sha256': self.digest(path)}
        manifest = {'schema_version': 1, 'bundle_id': bundle_id,
            'classifier_model_version': 'synthetic-v1',
            'taxonomy_version': 'synthetic-taxonomy-v1',
            'class_order': ['LV', 'MV', 'HV', 'MC'], 'assets': assets,
            'runtime': {'engine': 'openvino', 'device': 'CPU', 'precision': 'float32', 'threads': 1},
            'policy': {'min_views': 3, 'min_separation_seconds': .5,
                'deadline_seconds': 5, 'max_evidence': 5, 'max_tracks': 512,
                'retention_seconds': 60, 'min_confidence': .9,
                'max_outstanding': 16, 'max_owned_bytes': 32 * 1024 * 1024}}
        path = root / 'manifest.json'
        self.write_manifest(manifest, path)
        return path, manifest

    def write_manifest(self, value, path=None):
        (path or self.path).write_text(json.dumps(value, sort_keys=True, allow_nan=False), encoding='utf-8')

    def change_asset(self, name, changes):
        asset_path = self.path.parent / self.manifest['assets'][name]['path']
        value = json.loads(asset_path.read_text())
        value.update(changes)
        asset_path.write_text(json.dumps(value, sort_keys=True, allow_nan=False), encoding='utf-8')
        self.manifest['assets'][name]['sha256'] = self.digest(asset_path)
        self.write_manifest(self.manifest)

    def test_validated_bundle_binds_all_assets_and_complete_cpu_provenance(self):
        bundle = load_bundle(self.path,
            expected_detector_sha256=self.manifest['assets']['detector']['sha256'],
            expected_tracker_sha256=self.manifest['assets']['tracker']['sha256'])
        self.assertTrue(bundle.release_ready)
        self.assertEqual(bundle.readiness_reasons, ())
        self.assertEqual(bundle.bundle_id, BUNDLE)
        self.assertEqual(bundle.sha256, self.digest(self.path))
        self.assertEqual(set(bundle.files), set(ASSETS))
        for name in ASSETS:
            self.assertEqual(self.digest(bundle.files[name]), self.manifest['assets'][name]['sha256'])
        expected = {name + '_sha256': self.manifest['assets'][name]['sha256']
            for name in ('detector', 'tracker', 'classifier', 'taxonomy', 'preprocessing', 'calibration')}
        self.assertEqual(bundle.provenance, {**expected, 'engine': 'openvino',
            'device': 'CPU', 'precision': 'float32'})
        validate_provenance(bundle.provenance)

    def test_offline_motion_v2_requires_matching_runtime_and_validation_context(self):
        tracker = self.path.parent / self.manifest['assets']['tracker']['path']
        tracker.write_bytes((json.dumps(OFFLINE_TRACKER_CONFIG, sort_keys=True, separators=(',', ':'))
                             + '\n').encode('utf-8'))
        tracker_hash = tracker_config_sha256(OFFLINE_TRACKER_CONFIG)
        self.assertEqual(self.digest(tracker), tracker_hash)
        self.manifest['assets']['tracker']['sha256'] = tracker_hash
        detector_hash = self.manifest['assets']['detector']['sha256']
        self.write_manifest(self.manifest)

        with self.assertRaisesRegex(ValueError, 'tracker configuration differs'):
            load_bundle(self.path, allow_shadow=True)
        with self.assertRaisesRegex(ValueError, 'active detector and exact tracker hashes'):
            load_bundle(self.path, allow_offline_motion_v2=True)
        bindings = {'allow_offline_motion_v2': True, 'expected_detector_sha256': detector_hash,
                    'expected_tracker_sha256': tracker_hash}
        with self.assertRaisesRegex(ValueError, 'validation_context_hash_mismatch'):
            load_bundle(self.path, **bindings)
        self.assertFalse(load_bundle(self.path, allow_shadow=True, **bindings).release_ready)

        self.change_asset('validation', {'detector_sha256': detector_hash, 'tracker_sha256': tracker_hash})
        self.assertTrue(load_bundle(self.path, **bindings).release_ready)
        for change in ({'expected_detector_sha256': '1' * 64}, {'expected_tracker_sha256': '2' * 64}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                load_bundle(self.path, **{**bindings, **change})

    def test_each_asset_is_hash_bound_and_tampering_fails_even_in_shadow(self):
        for name in ASSETS:
            path = self.path.parent / self.manifest['assets'][name]['path']
            original = path.read_bytes()
            with self.subTest(asset=name):
                try:
                    path.write_bytes(original + b' TAMPERED')
                    with self.assertRaisesRegex(ValueError, 'hash changed'):
                        load_bundle(self.path, allow_shadow=True)
                finally:
                    path.write_bytes(original)

    def test_active_detector_and_tracker_hash_mismatches_fail_closed(self):
        for key in ('expected_detector_sha256', 'expected_tracker_sha256'):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'active detector/tracker'):
                load_bundle(self.path, **{key: 'f' * 64})

    def test_schema_assets_and_asset_fields_are_exact(self):
        mutations = []
        for field in ('schema_version', 'policy', 'runtime'):
            value = copy.deepcopy(self.manifest)
            del value[field]
            mutations.append(value)
        mutations.extend(({**self.manifest, 'schema_version': True},
                          {**self.manifest, 'extra': 'unexpected'},
                          {**self.manifest, 'class_order': ['MC', 'LV', 'MV', 'HV']}))
        missing = copy.deepcopy(self.manifest)
        del missing['assets']['calibration']
        mutations.append(missing)
        extra = copy.deepcopy(self.manifest)
        extra['assets']['classifier']['url'] = 'https://invalid.example/model'
        mutations.append(extra)
        for index, value in enumerate(mutations):
            with self.subTest(case=index):
                self.write_manifest(value)
                with self.assertRaises(ValueError):
                    load_bundle(self.path)

    def test_asset_paths_cannot_escape_or_reference_network_locations(self):
        for path in ('../classifier.bin', '/classifier.bin', 'C:/classifier.bin',
                     'https://invalid.example/model', r'..\classifier.bin',
                     'models//classifier.bin', 'classifier.bin:stream'):
            value = copy.deepcopy(self.manifest)
            value['assets']['classifier']['path'] = path
            self.write_manifest(value)
            with self.subTest(path=path), self.assertRaises(ValueError):
                load_bundle(self.path)

    def test_symlink_asset_and_symlink_manifest_are_rejected(self):
        target = self.path.parent / self.manifest['assets']['classifier']['path']
        link = self.path.parent / 'classifier-link.bin'
        try:
            link.symlink_to(target)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                self.skipTest("Windows account cannot create file symlinks")
            raise
        value = copy.deepcopy(self.manifest)
        value['assets']['classifier']['path'] = link.name
        self.write_manifest(value)
        with self.assertRaisesRegex(ValueError, 'symlink|reparse'):
            load_bundle(self.path)
        self.write_manifest(self.manifest)
        manifest_link = self.path.parent / 'manifest-link.json'
        manifest_link.symlink_to(self.path)
        with self.assertRaisesRegex(ValueError, 'symlink|reparse'):
            load_bundle(manifest_link)

    @unittest.skipUnless(sys.platform == 'win32', 'Windows junctions only')
    def test_windows_junctions_cannot_redirect_bundle_or_classifier(self):
        # Real directory reparse points can be exercised without file-symlink privileges.
        import _winapi
        root = self.path.parent
        link = root.parent / 'redirect'
        _winapi.CreateJunction(str(root), str(link))
        self.addCleanup(link.rmdir)
        with self.assertRaisesRegex(ValueError, 'symlink|reparse'):
            load_bundle(link / self.path.name)
        assets = root / 'assets'
        assets.mkdir()
        target = self.manifest['assets']['classifier']['path']
        (assets / 'copy.bin').write_bytes((root / target).read_bytes())
        redirect = root / 'assets-link'
        _winapi.CreateJunction(str(assets), str(redirect))
        self.addCleanup(redirect.rmdir)
        value = copy.deepcopy(self.manifest)
        value['assets']['classifier']['path'] = 'assets-link/copy.bin'
        self.write_manifest(value)
        with self.assertRaisesRegex(ValueError, 'symlink|reparse'):
            load_bundle(self.path)

    def test_runtime_has_no_gpu_auto_selection_or_unbounded_threads(self):
        changes = ({'device': 'GPU'}, {'device': 'AUTO'}, {'precision': 'float16'},
                   {'engine': 'onnxruntime'}, {'threads': True}, {'threads': 1.0},
                   {'threads': 0}, {'threads': 5}, {'provider': 'CUDA'})
        for change in changes:
            value = copy.deepcopy(self.manifest)
            value['runtime'].update(change)
            self.write_manifest(value)
            with self.subTest(change=change), self.assertRaises(ValueError):
                load_bundle(self.path)

    def test_policy_rejects_boolean_float_counts_and_capacity_excess(self):
        changes = [('min_views', True), ('min_views', 3.0), ('min_views', 2),
                   ('max_evidence', 6), ('max_tracks', 513), ('max_outstanding', 17),
                   ('max_owned_bytes', 32 * 1024 * 1024 + 1),
                   ('min_confidence', True), ('min_confidence', 1.01),
                   ('deadline_seconds', 0), ('retention_seconds', 301)]
        for field, replacement in changes:
            value = copy.deepcopy(self.manifest)
            value['policy'][field] = replacement
            self.write_manifest(value)
            with self.subTest(field=field, replacement=replacement), self.assertRaises(ValueError):
                load_bundle(self.path)
        value = copy.deepcopy(self.manifest)
        value['policy'].update(min_views=5, max_evidence=3)
        self.write_manifest(value)
        with self.assertRaises(ValueError):
            load_bundle(self.path)

    def test_ready_policy_must_be_compatible_with_scheduler_time_invariants(self):
        for change in ({'min_separation_seconds': .1}, {'retention_seconds': 1}):
            value = copy.deepcopy(self.manifest)
            value['policy'].update(change)
            self.write_manifest(value)
            with self.subTest(change=change), self.assertRaises(ValueError):
                load_bundle(self.path)

    def test_rehashed_taxonomy_tracker_and_preprocessing_mismatches_still_fail(self):
        cases = [('taxonomy', {'version': 'wrong-taxonomy'}),
                 ('tracker', {'algorithm': 'other_tracker'}),
                 ('preprocessing', {'color_model': 'BGR'})]
        for name, changes in cases:
            original = (self.path.parent / self.manifest['assets'][name]['path']).read_bytes()
            original_hash = self.manifest['assets'][name]['sha256']
            with self.subTest(asset=name):
                try:
                    self.change_asset(name, changes)
                    with self.assertRaises(ValueError):
                        load_bundle(self.path, allow_shadow=True)
                finally:
                    (self.path.parent / self.manifest['assets'][name]['path']).write_bytes(original)
                    self.manifest['assets'][name]['sha256'] = original_hash
                    self.write_manifest(self.manifest)

    def test_unapproved_artifact_is_shadow_only_and_cannot_replace_pointer(self):
        pointer = self.root / 'active-bundle.json'
        select_pointer(pointer, self.path)
        original = pointer.read_bytes()
        path, manifest = self.create_bundle('unapproved', OTHER)
        card_path = path.parent / manifest['assets']['model_card']['path']
        card = json.loads(card_path.read_text())
        card['selected_for_release'] = False
        card_path.write_text(json.dumps(card), encoding='utf-8')
        manifest['assets']['model_card']['sha256'] = self.digest(card_path)
        self.write_manifest(manifest, path)
        with self.assertRaisesRegex(ValueError, 'not ready'):
            load_bundle(path)
        shadow = load_bundle(path, allow_shadow=True)
        self.assertFalse(shadow.release_ready)
        self.assertIn('classifier_not_approved', shadow.readiness_reasons)
        with self.assertRaisesRegex(ValueError, 'exploratory bundle'):
            select_pointer(pointer, path, allow_shadow=True)
        self.assertEqual(pointer.read_bytes(), original)

    def test_cross_model_attestations_are_blocked_and_shadow_loading_is_read_only(self):
        pointer = self.root / 'active-bundle.json'
        select_pointer(pointer, self.path)
        original_pointer = pointer.read_bytes()
        cases = [('model_card', 'classifier_approval_hash_mismatch'),
                 ('calibration', 'calibration_model_hash_mismatch'),
                 ('validation', 'validation_context_hash_mismatch')]
        for asset, reason in cases:
            with self.subTest(asset=asset):
                path, manifest = self.create_bundle('cross-model-' + asset, OTHER)
                attestation_path = path.parent / manifest['assets'][asset]['path']
                attestation = json.loads(attestation_path.read_text())
                attestation['classifier_sha256'] = 'f' * 64
                attestation_path.write_text(json.dumps(attestation, sort_keys=True), encoding='utf-8')
                manifest['assets'][asset]['sha256'] = self.digest(attestation_path)
                self.write_manifest(manifest, path)
                files = [path] + [path.parent / item['path'] for item in manifest['assets'].values()]
                original_files = {item: item.read_bytes() for item in files}

                with self.assertRaisesRegex(ValueError, reason):
                    load_bundle(path)
                shadow = load_bundle(path, allow_shadow=True)
                self.assertFalse(shadow.release_ready)
                self.assertIn(reason, shadow.readiness_reasons)
                with self.assertRaisesRegex(ValueError, 'exploratory bundle'):
                    select_pointer(pointer, path, allow_shadow=True)
                self.assertEqual(pointer.read_bytes(), original_pointer)
                self.assertEqual(load_pointer(pointer).bundle_id, BUNDLE)
                for item, original in original_files.items():
                    self.assertEqual(item.read_bytes(), original)

    def test_calibration_and_real_data_attestations_are_required(self):
        cases = [('calibration', {'threshold': .1}, 'calibration_not_validated'),
                 ('validation', {'parity_passed': False}, 'real_data_acceptance_missing'),
                 ('validation', {'approved_by': ' '}, 'approval_record_invalid'),
                 ('validation', {'approved_at': '2099-01-01T00:00:00Z'}, 'approval_record_invalid')]
        for name, changes, reason in cases:
            asset_path = self.path.parent / self.manifest['assets'][name]['path']
            original, original_hash = asset_path.read_bytes(), self.manifest['assets'][name]['sha256']
            with self.subTest(changes=changes):
                try:
                    self.change_asset(name, changes)
                    with self.assertRaisesRegex(ValueError, 'not ready'):
                        load_bundle(self.path)
                    self.assertIn(reason, load_bundle(self.path, allow_shadow=True).readiness_reasons)
                finally:
                    asset_path.write_bytes(original)
                    self.manifest['assets'][name]['sha256'] = original_hash
                    self.write_manifest(self.manifest)

    def test_whole_bundle_pointer_supports_a_b_a_rollback_without_asset_mutation(self):
        pointer = self.root / 'active-bundle.json'
        second_path, second_manifest = self.create_bundle('candidate-b', OTHER)
        paths = [self.path, second_path]
        all_files = paths + [path.parent / item['path'] for path, manifest in
            ((self.path, self.manifest), (second_path, second_manifest))
            for item in manifest['assets'].values()]
        originals = {path: path.read_bytes() for path in all_files}
        for path, identity in ((self.path, BUNDLE), (second_path, OTHER), (self.path, BUNDLE)):
            selected = select_pointer(pointer, path)
            self.assertEqual(selected['bundle_id'], identity)
            loaded = load_pointer(pointer)
            self.assertEqual(loaded.bundle_id, identity)
            self.assertEqual(loaded.path, path)
            self.assertEqual(loaded.sha256, self.digest(path))
        for path, content in originals.items():
            self.assertEqual(path.read_bytes(), content)
        self.assertEqual(list(self.root.glob('.bundle-pointer-*.tmp')), [])

    def test_pointer_rejects_manifest_tampering_identity_change_and_traversal(self):
        pointer = self.root / 'active-bundle.json'
        original_pointer = select_pointer(pointer, self.path)
        original_manifest = self.path.read_bytes()
        self.path.write_bytes(original_manifest + b' ')
        with self.assertRaisesRegex(ValueError, 'changed contents'):
            load_pointer(pointer)
        self.path.write_bytes(original_manifest)
        for changes in ({'bundle_id': OTHER}, {'manifest_path': '../manifest.json'},
                        {'schema_version': True}, {'extra': 'unexpected'}):
            pointer.write_text(json.dumps({**original_pointer, **changes}), encoding='utf-8')
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                load_pointer(pointer)


if __name__ == '__main__':
    unittest.main()
