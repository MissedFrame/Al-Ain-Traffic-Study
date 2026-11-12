"""Capture provenance tests use mocked storage and never connect to a database."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

from traffic_api.tracking import TrackPersistence


class CaptureRuntimeMetadataTests(unittest.TestCase):
    @staticmethod
    def legacy_settings():
        # Frozen historical v1 metadata distinguishes the new capture revision.
        return {
            'input_size':640, 'precision':'FP32', 'confidence':0.25, 'nms_iou':0.45,
            'classes':['person','bicycle','car','motorcycle','bus','truck'],
            'classification':'generic COCO labels; LV/MV/HV not inferred',
            'detector':'OTVision YoloDetector', 'detection_profile':'standard',
            'detection_settings':{'profile':'standard','max_output_objects':300,'passes':1},
            'max_output_objects':300, 'tracker':'motion_v1',
            'tracker_settings':{
                'algorithm':'motion_v1','max_lost_seconds':1.5,'min_hits':3,'min_confidence':0.27,
                'tentative_lost_seconds':0.3,'assignment':'class-gated global motion',
                'recent_overlap_seconds':0.12,'recent_overlap_iou':0.38,
                'stale_track_gate_after_seconds':0.25,'max_tracks':512,
                'classes':['bicycle','bus','car','motorcycle','person','truck'],
            },
            'engine':'openvino',
            'runtime_requested':{'cpu_threads':6,'cpu_core_type':'performance','opencv_threads':1},
            'device':'cpu',
        }

    @classmethod
    def current_settings(cls):
        expected = cls.legacy_settings()
        expected['tracker'] = 'motion_v2'
        expected['tracker_settings'].update(
            algorithm='motion_v2', assignment='bounded-confidence class-gated global motion',
            recent_predicted_overlap=True, high_confidence=0.6, high_confidence_cost_discount=0.2,
            duplicate_birth_policy='exact_same_class_box')
        return expected

    def prepare_metadata(self, requests=None, tracker='motion'):
        with tempfile.TemporaryDirectory() as directory:
            weights = Path(directory) / 'nano.onnx'
            weights.write_bytes(b'fixture weights')
            settings = SimpleNamespace(
                analysis_device='cpu', analysis_weights=weights, analysis_detection_profile='standard',
                analysis_input_size=640, analysis_tracker=tracker, analysis_engine='openvino',
                analysis_cpu_threads=6, analysis_cpu_core_type='performance', analysis_opencv_threads=1,
                camera_stream_path='fixture-camera',
            )
            if requests is not None:
                settings.analysis_inference_requests = requests
            camera_id, model_id = uuid4(), uuid4()
            db = MagicMock()
            db.__enter__.return_value = db
            db.scalar.side_effect = [
                SimpleNamespace(id=camera_id, is_enabled=True, media_path='fixture-camera'), None, model_id,
            ]
            writer = MagicMock()
            writer.snapshot.return_value = {'capture_start_blocked': False}
            persistence = TrackPersistence(settings, lambda: db, writer=writer)
            self.assertEqual(persistence.prepare_capture(), camera_id)
            writer.prepare_capture.assert_called_once_with(camera_id, model_id,
                counting_context={'version':1,'lines':[]},turning_context=None)
            db.commit.assert_called_once_with()
            return db.execute.call_args.args[0].compile().params

    @staticmethod
    def expected_version(settings):
        weights_digest = hashlib.sha256(b'fixture weights').hexdigest()[:12]
        config_digest = hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()[:8]
        return f'nano-{weights_digest}-640-fp32-{config_digest}'

    def test_default_request_count_omits_request_metadata_and_pins_new_tracker_revision(self):
        expected = self.current_settings()
        for requests in (None, 1):
            with self.subTest(requests=requests):
                values = self.prepare_metadata(requests)
                self.assertEqual(values['settings'], expected)
                self.assertNotIn('inference_requests', values['settings']['runtime_requested'])
                self.assertEqual(values['version'], self.expected_version(expected))
                self.assertNotEqual(values['version'], self.expected_version(self.legacy_settings()))

    def test_three_requests_are_recorded_and_distinguish_model_configuration(self):
        expected = self.current_settings()
        expected['runtime_requested']['inference_requests'] = 3
        values = self.prepare_metadata(3)
        self.assertEqual(values['settings'], expected)
        self.assertEqual(values['version'], self.expected_version(expected))
        self.assertNotEqual(values['version'], self.expected_version(self.current_settings()))

    def test_new_motion_provenance_preserves_birth_floor_expiry_and_detection_settings(self):
        values = self.prepare_metadata()
        settings = values['settings']
        self.assertEqual(settings['tracker'], 'motion_v2')
        self.assertEqual(settings['tracker_settings']['high_confidence'], 0.6)
        self.assertEqual(settings['tracker_settings']['high_confidence_cost_discount'], 0.2)
        self.assertNotIn('high_confidence_cost_bonus', settings['tracker_settings'])
        self.assertEqual(settings['tracker_settings']['assignment'], 'bounded-confidence class-gated global motion')
        self.assertEqual(settings['tracker_settings']['min_confidence'], 0.27)
        self.assertEqual(settings['tracker_settings']['duplicate_birth_policy'], 'exact_same_class_box')
        self.assertTrue(settings['tracker_settings']['recent_predicted_overlap'])
        # Undo only the approved revision fields; all old defaults must match.
        settings['tracker'] = 'motion_v1'
        settings['tracker_settings'].update(algorithm='motion_v1', assignment='class-gated global motion')
        for field in ('high_confidence', 'high_confidence_cost_discount',
                      'duplicate_birth_policy', 'recent_predicted_overlap'):
            del settings['tracker_settings'][field]
        self.assertEqual(settings, self.legacy_settings())

    def test_iou_capture_provenance_and_digest_remain_unchanged(self):
        expected = self.legacy_settings()
        expected.update(tracker='OTVision IouTracker', tracker_settings={'missed_frames':10})
        values = self.prepare_metadata(tracker='iou')
        self.assertEqual(values['settings'], expected)
        self.assertEqual(values['version'], self.expected_version(expected))


if __name__ == '__main__':
    unittest.main()
