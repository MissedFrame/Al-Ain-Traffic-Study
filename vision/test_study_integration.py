"""Offline worker regression: classification never rewrites generic results."""
import copy
from datetime import datetime,timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from worker import run_worker
from motion_tracker import MotionTracker
from test_worker import FakeDetector
from OTVision.domain.detection import Detection
from study_classification.tests.test_contracts_bundle import token,assessment


class FakeStudy:
    instances=[]
    malformed=False
    def __init__(self,**kwargs):
        self.pending=[];self.sources=[];self.closed=False
        self._health={'enabled':True,'ready':True,'state':'shadow','reason':'synthetic_test_only'}
        type(self).instances.append(self)
    def submit_frame(self,bgr,metadata):
        self.sources.append(bgr.copy())
        if metadata['frame_id']==1:
            self.pending.append({'type':'assessment','image':'synthetic'} if self.malformed else assessment(status='unknown'))
    def poll_results(self):
        result,self.pending=self.pending,[];return result
    def snapshot(self):return dict(self._health)
    def close(self):self.closed=True


class LiveStudyWorkerTests(unittest.TestCase):
    def test_shadow_and_malformed_results_preserve_all_generic_frames_and_pixels(self):
        with tempfile.TemporaryDirectory(prefix='study-worker-synthetic-') as directory:
            path=Path(directory)/'generated.avi'
            video=cv2.VideoWriter(str(path),cv2.VideoWriter_fourcc(*'MJPG'),10,(96,64))
            self.assertTrue(video.isOpened())
            for index in range(6):video.write(np.full((64,96,3),index*20,np.uint8))
            video.release()
            outputs=[]
            class FixedTime(datetime):
                @classmethod
                def now(cls,tz=None):return datetime(2026,11,8,10,0,0,tzinfo=timezone.utc)
            for mode in ('disabled','shadow','malformed'):
                FakeStudy.malformed=mode=='malformed'
                payload=[]
                # This fake sidecar advertises the new revision solely to test
                # isolation/error handling; it never loads or approves a bundle.
                from study_classification.pipeline import TRACKER_CONFIG
                with patch('worker.datetime',FixedTime), patch('study_classification.pipeline.TRACKER_CONFIG',
                        {**TRACKER_CONFIG,'algorithm':'motion_v2'}):
                    result=run_worker(str(path),offline=True, offline_origin='2026-01-01T00:00:00+00:00',weights=Path('synthetic-injected.onnx'),
                        session_id=token().session_id,max_fps=1000,max_frames=None,
                        detector=FakeDetector([Detection('car',.9,20,15,45,30)]),trackers=MotionTracker(),
                        engine='openvino',pipelined_output=True,emit=payload.append,
                        study_enabled=mode!='disabled',study_camera_id=token().camera_id,study_factory=FakeStudy)
                self.assertEqual(result,0)
                frames=[item for item in payload if item['type']=='frame']
                outputs.append([{key:item[key] for key in ('session_id','frame_id','width','height','objects','image_jpeg_base64')} for item in frames])
                self.assertTrue(FakeStudy.instances[-1].closed)
                if mode=='shadow':self.assertTrue(any(item['type']=='assessment' for item in payload))
                if mode=='malformed':self.assertFalse(any(item['type']=='assessment' for item in payload))
            self.assertEqual(outputs[0],outputs[1]);self.assertEqual(outputs[0],outputs[2])
            self.assertEqual(len(outputs[0]),6)

    def test_v2_tracking_cannot_claim_legacy_study_bundle_compatibility(self):
        with tempfile.TemporaryDirectory(prefix='study-revision-synthetic-') as directory:
            path=Path(directory)/'generated.avi'
            video=cv2.VideoWriter(str(path),cv2.VideoWriter_fourcc(*'MJPG'),10,(96,64))
            self.assertTrue(video.isOpened())
            for _ in range(3):video.write(np.zeros((64,96,3),np.uint8))
            video.release()
            payload=[]
            calls=[]
            class RefuseStudyInitialization:
                def __new__(cls,**kwargs):
                    calls.append(kwargs['enabled'])
                    if kwargs['enabled']:
                        raise AssertionError('Incompatible tracker must not activate a study bundle')
                    return FakeStudy(**kwargs)
            result=run_worker(str(path),offline=True, offline_origin='2026-01-01T00:00:00+00:00',weights=Path('synthetic-injected.onnx'),
                session_id=token().session_id,max_fps=1000,max_frames=None,
                detector=FakeDetector([Detection('car',.9,20,15,45,30)]),trackers=MotionTracker(),
                engine='openvino',emit=payload.append,study_enabled=True,
                study_camera_id=token().camera_id,study_factory=RefuseStudyInitialization)
            self.assertEqual(result,0)
            self.assertEqual(calls,[False])
            ready=next(item for item in payload if item['type']=='ready')
            self.assertEqual(ready['study_classification']['state'],'error')
            self.assertEqual(ready['study_classification']['reason'],'incompatible_detector_pipeline')
            self.assertFalse(ready['study_classification']['ready'])
            self.assertFalse(any(item['type']=='assessment' for item in payload))
            frames=[item for item in payload if item['type']=='frame']
            self.assertEqual(len(frames),3)
            self.assertTrue(all(item['tracking']['algorithm']=='motion_v2' for item in frames))
            self.assertTrue(frames[-1]['objects'][0]['confirmed'])
