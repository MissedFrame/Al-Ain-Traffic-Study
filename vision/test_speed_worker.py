"""Source-clock and speed adapter checks; fake media and synthetic boxes only."""
from datetime import datetime, timezone
from fractions import Fraction
from itertools import count
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import queue
import time

import numpy as np

from source_time import MediaPresentationClock
from worker import (CapturedFrame, DecodedFrame, LatestFrameReader, WorkerError,
                    analyze_frame, build_parser, load_speed_tracker,
                    materialize_frame, run_worker, speed_frame_metadata)
from study_tools.speed_tracker import SpeedTracker
from test_worker import FakeDetector

CAMERA='11111111-1111-4111-8111-111111111111'
CALIBRATION={'calibration_id':'synthetic-worker-test','version':1,
    'gate_a':[[.1,.3],[.9,.3]],'gate_b':[[.1,.7],[.9,.7]],
    'distance_m':10,'max_gap_s':.5,'max_traversal_s':10,
    'status':'draft','test_only':True}


def captured(number, clock=None):
    return CapturedFrame(number,datetime(2026,11,12,tzinfo=timezone.utc),
        np.zeros((40,40,3),np.uint8),source_time=clock)


def box(y, observed=True):
    return {'track_id':'session:1','label':'car','box':[.4,y-.1,.6,y],
            'confirmed':True,'observed':observed,'confidence':.9}


class SpeedWorkerTests(unittest.TestCase):
    def test_native_clock_preserves_raw_rational_pts_within_epoch(self):
        clock=MediaPresentationClock('test-source')
        first=clock.observe(-17,Fraction(1001,24000))
        later=clock.observe(-13,Fraction(1001,24000))
        self.assertEqual(first,{'epoch':'test-source','pts':-17,'time_base_num':1001,
            'time_base_den':24000,'time_base':'1001/24000','relative_seconds':0.})
        self.assertEqual(later['relative_seconds'],float(Fraction(4004,24000)))
        self.assertEqual(later['epoch'],first['epoch'])

    def test_missing_invalid_regressing_and_changed_base_fence_generations(self):
        clock=MediaPresentationClock('test-source')
        first=clock.observe(10,Fraction(1,1000))
        self.assertIsNone(clock.observe(None,Fraction(1,1000)))
        after_missing=clock.observe(11,Fraction(1,1000))
        regression=clock.observe(2,Fraction(1,1000))
        changed_base=clock.observe(3,Fraction(1,100))
        self.assertEqual(len({v['epoch'] for v in (first,after_missing,regression,changed_base)}),4)
        for pts,base in ((True,Fraction(1,25)),(1,.04),(2**63,Fraction(1,25)),(1,Fraction(1,2**64))):
            self.assertIsNone(clock.observe(pts,base))

    def test_live_decoder_metadata_survives_selection_and_materialization(self):
        native=SimpleNamespace(pts=9001,time_base=Fraction(1,90000),
            to_ndarray=lambda **_:np.zeros((2,3,3),np.uint8))
        class Container:
            streams=SimpleNamespace(video=[SimpleNamespace(thread_type=None)])
            def __enter__(self):return self
            def __exit__(self,*_):return False
            def decode(self,_):
                yield native
                reader.stop_event.set()
        reader=LatestFrameReader('fake-live',offline=False,source_epoch='decoder-1',
            av_module=SimpleNamespace(open=lambda *_,**__:Container()))
        reader._decode()
        self.assertTrue(reader.errors.empty())
        decoded=reader.frames.get_nowait()
        self.assertIsInstance(decoded,DecodedFrame)
        frame=materialize_frame(decoded)
        self.assertEqual(frame.source_time['pts'],9001)
        self.assertEqual(frame.source_time['time_base_den'],90000)
        self.assertEqual(frame.source_time['epoch'],'decoder-1')
        self.assertIsNot(frame.source_time,decoded.source_time)

    def test_no_calibration_is_disabled_and_config_requires_registered_identity(self):
        self.assertIsNone(load_speed_tracker(None,None))
        metadata=speed_frame_metadata(None,None,captured(1),'session',[],None)
        self.assertEqual(metadata['status'],'disabled')
        self.assertIsNone(metadata['calibration_id'])
        self.assertFalse(metadata['field_accepted'])
        with TemporaryDirectory() as directory:
            path=Path(directory)/'calibration.json'
            path.write_text(json.dumps(CALIBRATION),encoding='utf-8')
            for camera in (None,'not-a-camera-uuid'):
                with self.assertRaises(WorkerError):load_speed_tracker(path,camera)
            tracker=load_speed_tracker(path,CAMERA)
            path.write_text('{}',encoding='utf-8')
            self.assertEqual(tracker.calibration['calibration_id'],CALIBRATION['calibration_id'])
            with self.assertRaises(WorkerError):load_speed_tracker(path,CAMERA)

    def test_configured_speed_uses_pts_and_retains_completed_evidence(self):
        tracker=SpeedTracker(CALIBRATION)
        clock=MediaPresentationClock('synthetic-source')
        for number,y in enumerate((.15,.2,.4,.6,.8),1):
            metadata=speed_frame_metadata(tracker,CAMERA,
                captured(number,clock.observe((number-1)*100,Fraction(1,1000))),
                'session',[box(y)],{'algorithm':'motion_v2'})
        self.assertEqual(metadata['status'],'experimental')
        self.assertEqual(len(metadata['measurements']),1)
        record=metadata['measurements'][0]
        self.assertAlmostEqual(record['speed_kmh'],180.)
        self.assertEqual(record['crossings'][0]['before']['source_time']['pts'],100)
        self.assertEqual(record['crossings'][1]['after']['source_time']['pts'],400)
        self.assertEqual(metadata['tracks']['session:1']['speed_kmh'],record['speed_kmh'])
        self.assertTrue(metadata['test_only'])
        self.assertFalse(record['field_accepted'])

    def test_missing_clock_and_iou_are_unavailable_without_synthetic_time(self):
        for clock,tracking in ((None,{'algorithm':'motion_v2'}),
            ({'epoch':'x','pts':1,'time_base_num':1,'time_base_den':25},None)):
            metadata=speed_frame_metadata(SpeedTracker(CALIBRATION),CAMERA,
                captured(1,clock),'session',[box(.2)],tracking)
            self.assertEqual(metadata['status'],'unavailable')
            self.assertEqual(metadata['measurements'],[])

    def test_motion_observations_are_explicit_and_mirror_engine_status(self):
        class Motion:
            algorithm='motion_v2'
            min_hits=1
            max_lost_seconds=1.5
            def update(self,*_):
                item=box(.2);item['track_id']='1';item.pop('observed')
                return {'objects':[item],'ended_ids':[]}
        clock=MediaPresentationClock('synthetic-source').observe(100,Fraction(1,1000))
        result=analyze_frame(captured(1,clock),FakeDetector([]),Motion(),count(1),'session',
            speed_tracker=SpeedTracker(CALIBRATION),speed_camera_id=CAMERA)
        self.assertTrue(result.metadata['objects'][0]['observed'])
        self.assertEqual(result.metadata['objects'][0]['speed'],result.metadata['speed']['tracks']['session:1'])
        self.assertEqual(result.metadata['source_time'],clock)

    def test_parser_speed_flags_have_no_default_calibration(self):
        parser=build_parser()
        baseline=['--input-file','fake.mp4','--session-id','session']
        self.assertIsNone(parser.parse_args(baseline).speed_calibration)
        args=parser.parse_args(baseline+['--speed-calibration','draft.json','--speed-camera-id',CAMERA])
        self.assertEqual(args.speed_calibration,Path('draft.json'))
        self.assertEqual(args.speed_camera_id,CAMERA)

    def test_run_worker_serial_and_ordered_async_share_speed_adapter(self):
        from motion_tracker import MotionTracker
        class Reader:
            def __init__(self,*_,**__):
                clock=MediaPresentationClock('fake-reader')
                self.items=[captured(i,clock.observe(i,Fraction(1,25))) for i in range(1,4)]
                self.frames=queue.Queue()
                for item in self.items:self.frames.put(item)
                self.errors=queue.Queue()
                self.thread=SimpleNamespace(is_alive=lambda:False)
                self.offline=True
                self.closed=False
            def start(self):pass
            def close(self):self.closed=True
            def metrics(self):return {'source_frames_decoded':3,'frames_replaced':0}
        def ordered(reader,detector,*_,**__):
            for item in reader.items:yield item,detector,time.perf_counter(),0.
        with TemporaryDirectory() as directory:
            source=Path(directory)/'fake-input.mp4';source.touch()
            calibration=Path(directory)/'calibration.json'
            calibration.write_text(json.dumps(CALIBRATION),encoding='utf-8')
            for requests in (1,3):
                with self.subTest(requests=requests),patch('worker.LatestFrameReader',Reader), \
                        patch('async_inference.ordered_frames',ordered):
                    output=[]
                    result=run_worker(str(source),offline=True,offline_origin='2026-11-12T00:00:00Z',
                        weights=Path('injected-no-model'),session_id='session',max_fps=10000,max_frames=3,
                        detector=FakeDetector([]),trackers=MotionTracker(),engine='openvino',
                        inference_requests=requests,emit=output.append,
                        speed_calibration=calibration,speed_camera_id=CAMERA)
                    self.assertEqual(result,0)
                    frames=[v for v in output if v['type']=='frame']
                    self.assertEqual([v['frame_id'] for v in frames],[1,2,3])
                    self.assertEqual([v['source_time']['pts'] for v in frames],[1,2,3])
                    self.assertTrue(all(v['speed']['status']=='experimental' for v in frames))
                    self.assertTrue(all(not v['speed']['field_accepted'] for v in frames))


if __name__=='__main__':unittest.main()
