"""Synthetic integration hooks; no real model, camera, or network access."""
import copy
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import weakref

import numpy as np

from study_classification.bundle import OFFLINE_TRACKER_CONFIG, tracker_config_sha256
from study_classification.crops import CropConfig
from study_classification.pipeline import StudyPipeline
from study_classification.tests.test_aggregation import provenance, token
from study_classification.tests.test_scheduler import wait_for


class PipelineAdapter:
    def __init__(self, bundle):
        self.crop_config = CropConfig(input_size=64, min_laplacian_variance=0, reject_boundary=False)
        self.entered, self.release = threading.Event(), threading.Event()
        self.calls, self.pixel, self.crop_reference = 0, None, None

    def predict(self, crop):
        self.calls += 1
        self.crop_reference = weakref.ref(crop)
        self.entered.set()
        if not self.release.wait(2.):
            raise RuntimeError('synthetic test gate timed out')
        self.pixel = int(crop[0, 0, 0])
        return (.9, .05, .03, .02)


class PipelineTests(unittest.TestCase):
    def make(self):
        identity = token()
        bundle = SimpleNamespace(bundle_id=identity.bundle_id, provenance=provenance(),
            release_ready=False, manifest={'classifier_model_version': 'test-model',
                'taxonomy_version': 'test-taxonomy', 'policy': {
                    'min_views': 3, 'min_separation_seconds': .5, 'deadline_seconds': 5.,
                    'max_evidence': 5, 'max_tracks': 512, 'retention_seconds': 60.,
                    'min_confidence': .7, 'max_outstanding': 16, 'max_owned_bytes': 32*1024*1024}})
        adapters = []
        def factory(value):
            self.assertIs(value, bundle)
            adapters.append(PipelineAdapter(value))
            return adapters[-1]
        with patch('study_classification.pipeline.load_bundle', return_value=bundle), patch(
                'study_classification.pipeline.file_sha256', return_value='f'*64):
            pipeline = StudyPipeline(enabled=True, manifest='synthetic.json', detector_path='synthetic.onnx',
                camera_id=identity.camera_id, session_id=identity.session_id, offline=True,
                allow_unapproved_shadow=True, adapter_factory=factory)
        self.assertTrue(pipeline.snapshot()['ready'], pipeline.snapshot())
        adapter, = adapters
        def cleanup():
            adapter.release.set()
            pipeline.close()
        self.addCleanup(cleanup)
        return pipeline, adapter

    def metadata(self, *objects):
        return {'frame_id': 1, 'timestamp': token().source_occurred_at,
                'objects': list(objects)}

    def obj(self, label='car', track=1, confirmed=True):
        return {'track_id': f'{token().session_id}:{track}', 'label': label,
                'confirmed': confirmed, 'box': [.1, .1, .9, .9], 'confidence': .83}

    def test_disabled_default_never_loads_bundle_or_adapter(self):
        with patch('study_classification.pipeline.load_bundle') as loader:
            pipeline = StudyPipeline()
        self.assertFalse(pipeline.snapshot()['ready'])
        self.assertIsNone(pipeline.scheduler)
        loader.assert_not_called()

    def test_unapproved_shadow_requires_explicit_offline(self):
        with patch('study_classification.pipeline.load_bundle') as loader:
            pipeline = StudyPipeline(enabled=True, offline=False, allow_unapproved_shadow=True,
                camera_id=token().camera_id, session_id=token().session_id)
        self.assertFalse(pipeline.snapshot()['ready'])
        loader.assert_not_called()

    def test_motion_v2_passes_exact_bundle_bindings_only_offline(self):
        for offline in (False, True):
            with self.subTest(offline=offline), patch('study_classification.pipeline.load_bundle',
                    side_effect=ValueError('synthetic bundle rejected')) as loader, patch(
                    'study_classification.pipeline.file_sha256', return_value='f' * 64):
                pipeline = StudyPipeline(enabled=True, manifest='synthetic.json', detector_path='synthetic.onnx',
                    camera_id=token().camera_id, session_id=token().session_id,
                    offline=offline, tracker_algorithm='motion_v2')
            self.assertFalse(pipeline.snapshot()['ready'])
            if offline:
                loader.assert_called_once_with(Path('synthetic.json'), expected_detector_sha256='f' * 64,
                    expected_tracker_sha256=tracker_config_sha256(OFFLINE_TRACKER_CONFIG),
                    allow_offline_motion_v2=True, allow_shadow=False)
            else:
                loader.assert_not_called()

    def test_source_crop_is_owned_before_annotation_and_generic_metadata_unchanged(self):
        pipeline, adapter = self.make()
        metadata = self.metadata(self.obj())
        original = copy.deepcopy(metadata)
        frame = np.full((100, 100, 3), 23, dtype=np.uint8)
        pipeline.submit_frame(frame, metadata)
        self.assertEqual(metadata, original)
        self.assertTrue(adapter.entered.wait(1.))
        frame[:] = 0  # Simulates preview annotation/decoder buffer reuse.
        adapter.release.set()
        wait_for(lambda: pipeline.scheduler.snapshot()['owned_bytes'] == 0)
        self.assertEqual(adapter.pixel, 23)
        self.assertIsNone(adapter.crop_reference())
        self.assertEqual(metadata, original)
        event, = pipeline.poll_results()
        self.assertEqual(event['assessment_status'], 'pending')
        self.assertIsNone(event['study_class'])
        self.assertEqual(event['observed_label'], 'car')
        self.assertEqual(event['source_track_id'], 1)
        self.assertEqual(pipeline.snapshot()['state'], 'shadow')

    def test_person_bicycle_emit_metadata_without_pixels_or_inference(self):
        pipeline, adapter = self.make()
        metadata = self.metadata(self.obj('person', 1), self.obj('bicycle', 2))
        before = copy.deepcopy(metadata)
        pipeline.submit_frame(np.zeros((100, 100, 3), np.uint8), metadata)
        self.assertEqual(metadata, before)
        self.assertEqual(adapter.calls, 0)
        self.assertEqual(pipeline.scheduler.snapshot()['owned_bytes'], 0)
        events = pipeline.poll_results()
        self.assertEqual(len(events), 2)
        self.assertTrue(all(event['assessment_status'] == 'not_applicable' for event in events))
        self.assertTrue(all(event['study_class'] is None for event in events))

    def test_unconfirmed_and_wrong_session_tracks_never_enqueue(self):
        pipeline, adapter = self.make()
        wrong = self.obj(track=2)
        wrong['track_id'] = '11111111-1111-4111-8111-111111111111:2'
        metadata = self.metadata(self.obj(confirmed=False), wrong)
        pipeline.submit_frame(np.zeros((100, 100, 3), np.uint8), metadata)
        self.assertEqual(adapter.calls, 0)
        self.assertEqual(pipeline.scheduler.snapshot()['outstanding'], 0)
        self.assertEqual(pipeline.poll_results(), [])


if __name__ == '__main__':
    unittest.main()
