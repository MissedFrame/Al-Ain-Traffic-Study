"""Synthetic-only tests for the OTVision worker (no RTSP/camera input)."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
from itertools import count
import cv2
import numpy as np
import unittest

from OTVision.application.config import Config, TrackConfig
from OTVision.application.get_current_config import GetCurrentConfig
from OTVision.domain.current_config import CurrentConfig
from OTVision.domain.detection import Detection
from OTVision.domain.frame import DetectedFrame
from OTVision.track.tracker.tracker_plugin_iou import IouTracker

from worker import (
    CLASSES,
    CapturedFrame,
    DecodedFrame,
    LatestFrameReader,
    WorkerError,
    _validate_source,
    adapt_detection_for_tracker,
    build_parser,
    encode_bounded_jpeg,
    process_frame,
    materialize_frame,
    run_worker,
    trim_tracker_histories,
)


class FakeDetector:
    classifications = {0: "person", 1: "bicycle", 2: "car", 3: "motorcycle", 5: "bus", 7: "truck"}

    def __init__(self, detections: list[Detection]):
        self.detections = detections

    def _predict(self, frame):
        return DetectedFrame(
            no=frame["frame"],
            occurrence=frame["occurrence"],
            source=frame["source"],
            output=frame["output"],
            detections=self.detections,
            image=frame["data"],
        )


def make_trackers():
    get_config = GetCurrentConfig(CurrentConfig(Config(track=TrackConfig())))
    return {label: IouTracker(get_config) for label in CLASSES}


class WorkerTests(unittest.TestCase):
  def test_live_reader_defers_conversion_and_drops_only_unselected_native_frames(self):
    from types import SimpleNamespace

    conversion_calls = []
    class NativeFrame:
      def __init__(self,index):
        self.index=index
      def to_ndarray(self,format):
        conversion_calls.append((self.index,format))
        return np.full((2,3,3),self.index,dtype=np.uint8)
    native_frames=[NativeFrame(index) for index in range(3)]
    stream=SimpleNamespace(thread_type=None)
    class Container:
      streams=SimpleNamespace(video=[stream])
      def __enter__(self):return self
      def __exit__(self,*_args):return False
      def decode(self,_stream):
        for frame in native_frames:
          yield frame
        # Simulate an explicit shutdown after the final synthetic decode.
        reader.stop_event.set()
    class FakeAv:
      @staticmethod
      def open(*_args,**_kwargs):return Container()

    reader=LatestFrameReader('rtsp://127.0.0.1:8554/alain-camera-01',offline=False,av_module=FakeAv)
    reader._decode()
    self.assertEqual(stream.thread_type,'SLICE')
    self.assertTrue(reader.ended.is_set())
    self.assertTrue(reader.errors.empty())
    self.assertEqual(conversion_calls,[])
    self.assertEqual(reader.metrics(),{'source_frames_decoded':3,'frames_replaced':2})
    selected=reader.frames.get_nowait()
    self.assertIsInstance(selected,DecodedFrame)
    self.assertEqual(selected.frame_id,3)
    self.assertIs(selected.native,native_frames[-1])
    captured=materialize_frame(selected)
    self.assertEqual(conversion_calls,[(2,'bgr24')])
    self.assertEqual(captured.frame_id,3)
    self.assertEqual(captured.bgr.shape,(2,3,3))
    self.assertTrue(np.all(captured.bgr==2))

  def test_materialize_keeps_existing_captured_frame_unchanged(self):
    frame=CapturedFrame(7,datetime.now(timezone.utc),np.ones((2,2,3),dtype=np.uint8))
    self.assertIs(materialize_frame(frame),frame)

  def test_pyav_native_frame_remains_valid_after_decoder_advances(self):
    try:
      import av
    except ImportError:
      self.skipTest('PyAV is not installed in this test environment')
    from tempfile import TemporaryDirectory
    from pathlib import Path
    from datetime import timedelta
    with TemporaryDirectory() as directory:
      path=Path(directory)/'retained-frame.avi'
      writer=cv2.VideoWriter(str(path),cv2.VideoWriter_fourcc(*'MJPG'),10,(64,48))
      if not writer.isOpened():
        self.skipTest('OpenCV MJPEG writer is unavailable on this host')
      expected=np.zeros((48,64,3),dtype=np.uint8)
      expected[:]=[24,72,144]
      for color in ([24,72,144],[96,32,180],[8,196,40],[220,120,16]):
        image=np.empty_like(expected)
        image[:]=color
        writer.write(image)
      writer.release()
      native=None
      decoded_count=0
      with av.open(str(path)) as container:
        stream=container.streams.video[0]
        decoded=iter(container.decode(stream))
        native=next(decoded)
        decoded_count=1+sum(1 for _ in decoded)
      retained=materialize_frame(DecodedFrame(1,datetime.now(timezone.utc),native,1.0))
      self.assertEqual(decoded_count,4)
      self.assertEqual(retained.bgr.shape,(48,64,3))
      self.assertTrue(np.all(np.abs(retained.bgr.astype(np.int16)-expected.astype(np.int16))<12))

  def test_experimental_tiling_cannot_open_a_live_camera_source(self):
    with self.assertRaisesRegex(WorkerError,'restricted to offline'):
      run_worker('rtsp://127.0.0.1:8554/alain-camera-01',offline=False,
                 weights=__import__('pathlib').Path('unused.onnx'),session_id='offline-only',
                 max_fps=30,max_frames=1,detection_profile='accuracy',
                 detector=object(),trackers={})

  def test_repaired_profile_rejects_live_input_and_unpinned_model(self):
    from pathlib import Path
    from tempfile import TemporaryDirectory

    settings = dict(input_size=1280, tracker_profile='confirmed-relative-center',
                    session_id='test-repaired-admission', max_fps=30, max_frames=1)
    for engine, device in (('openvino', 'cpu'), ('onnxruntime', 'cuda')):
      with self.subTest(engine=engine), self.assertRaisesRegex(WorkerError, 'requires offline OpenVINO CPU'):
        run_worker('rtsp://127.0.0.1:8554/alain-camera-01', offline=False,
                   weights=Path('unused.onnx'), engine=engine, device=device, **settings)
    with TemporaryDirectory() as directory:
      path = Path(directory) / 'wrong-model.onnx'
      path.write_bytes(b'unpinned fixture weights')
      with self.assertRaisesRegex(WorkerError, 'pinned YOLOv8m-1280'):
        run_worker(str(path), offline=True, offline_origin='2026-01-01T00:00:00Z',
                   weights=path, engine='openvino', **settings)
      with self.assertRaisesRegex(WorkerError, 'fallback disabled'):
        run_worker(str(path), offline=True, offline_origin='2026-01-01T00:00:00Z', weights=path,
                   engine='onnxruntime', device='cuda', allow_cpu_fallback=True, **settings)

  def test_crowded_frame_retains_more_than_100_objects_with_a_300_object_bound(self):
    from motion_tracker import MotionTracker
    image = np.zeros((720,1280,3),dtype=np.uint8)
    detections = [Detection('car',.9,10+(i%25)*45,10+(i//25)*45,20,20) for i in range(350)]
    result = process_frame(CapturedFrame(1,datetime.now(timezone.utc),image),
                           FakeDetector(detections),MotionTracker(),count(1),'crowded')
    self.assertEqual(len(result['objects']),300)
    self.assertEqual(len({obj['track_id'] for obj in result['objects']}),300)

  def test_motion_worker_skips_degenerate_boxes_and_keeps_timestamp_consistent_on_rollback(self):
    from datetime import timedelta
    from motion_tracker import MotionTracker
    tracker = MotionTracker()
    ids = count(1)
    start = datetime(2026,11,6,tzinfo=timezone.utc)
    image = np.zeros((100,100,3),dtype=np.uint8)
    detector = FakeDetector([Detection('person',.9,20,10,30,70),
                             Detection('car',.9,110,10,10,20),
                             Detection('bus',.9,10,10,0,20)])
    first = process_frame(CapturedFrame(1,start,image),detector,tracker,ids,'clock')
    self.assertEqual(len(first['objects']),1)
    rolled = process_frame(CapturedFrame(2,start-timedelta(seconds=3),image),detector,tracker,ids,'clock')
    self.assertEqual(rolled['timestamp'],first['timestamp'])
    self.assertEqual(rolled['objects'][0]['track_id'],first['objects'][0]['track_id'])
    self.assertLessEqual(rolled['objects'][0]['first_seen_at'],rolled['timestamp'])

  def test_motion_worker_reports_actual_revision_and_configured_lifecycle(self):
    from datetime import timedelta
    from motion_tracker import MotionTracker
    tracker = MotionTracker(max_lost_seconds=.75, min_hits=2)
    ids = count(1)
    start = datetime(2026,11,9,tzinfo=timezone.utc)
    image = np.zeros((100,100,3),dtype=np.uint8)
    detector = FakeDetector([Detection('car',.9,20,10,30,70)])
    first = process_frame(CapturedFrame(1,start,image),detector,tracker,ids,'revision')
    second = process_frame(CapturedFrame(2,start+timedelta(seconds=.03),image),detector,tracker,ids,'revision')
    self.assertEqual(first['tracking'],{
        'algorithm':'motion_v2','max_lost_seconds':.75,'min_hits':2,'ended_ids':[],
    })
    self.assertFalse(first['objects'][0]['confirmed'])
    self.assertTrue(second['objects'][0]['confirmed'])
    expired = process_frame(CapturedFrame(3,start+timedelta(seconds=1),image),
                            FakeDetector([]),tracker,ids,'revision')
    self.assertEqual(expired['objects'],[])
    self.assertEqual(expired['tracking']['ended_ids'],['revision:1'])

  def test_motion_worker_preserves_observations_and_emits_authoritative_end_ids(self):
    from datetime import timedelta
    from motion_tracker import MotionTracker
    trackers = MotionTracker()
    ids = count(1)
    detector = FakeDetector([Detection('person', .9, 20, 10, 30, 70)])
    start = datetime(2026, 11, 6, tzinfo=timezone.utc)
    def frame(number, actual_detector):
        return process_frame(CapturedFrame(number, start+timedelta(seconds=number/30), np.zeros((100,100,3),dtype=np.uint8)),
                             actual_detector, trackers, ids, 'motion-session')
    first = frame(1, detector)
    self.assertFalse(first['objects'][0]['confirmed'])
    frame(2, detector)
    confirmed = frame(3, detector)
    self.assertTrue(confirmed['objects'][0]['confirmed'])
    self.assertEqual(confirmed['objects'][0]['track_hits'], 3)
    self.assertEqual(confirmed['objects'][0]['box'], [.2,.1,.5,.8])
    self.assertEqual(confirmed['objects'][0]['first_frame_id'], 1)
    for number in range(4,24):
        missed = frame(number, FakeDetector([]))
        self.assertEqual(missed['tracking']['ended_ids'], [])
        self.assertEqual(missed['objects'], [])
    reacquired = frame(24, detector)
    self.assertEqual(reacquired['objects'][0]['track_id'], 'motion-session:1')
    self.assertEqual(reacquired['objects'][0]['track_hits'], 4)
    expired = frame(80, FakeDetector([]))
    self.assertEqual(expired['tracking']['ended_ids'], ['motion-session:1'])

  def test_pipelined_offline_output_keeps_every_frame_and_its_exact_image_and_objects(self):
    from tempfile import TemporaryDirectory
    from pathlib import Path
    with TemporaryDirectory() as directory:
        path = Path(directory) / 'ordered.avi'
        writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*'MJPG'), 10, (64, 48))
        if not writer.isOpened():
            self.skipTest('OpenCV MJPEG writer is unavailable')
        for i in range(12):
            writer.write(np.full((48, 64, 3), i * 16, dtype=np.uint8))
        writer.release()
        outputs = []
        for pipeline in (False, True):
            payloads = []
            run_worker(str(path), offline=True, offline_origin='2026-01-01T00:00:00+00:00', weights=Path('injected.onnx'),
                       session_id='same-session', max_fps=1000, max_frames=None,
                       detector=FakeDetector([Detection('car', .9, 10, 10, 15, 15)]),
                       trackers=make_trackers(), pipelined_output=pipeline, emit=payloads.append)
            frames = [p for p in payloads if p['type'] == 'frame']
            self.assertEqual([p['frame_id'] for p in frames], list(range(1, 13)))
            outputs.append([{k:p[k] for k in ('frame_id','session_id','width','height','objects','image_jpeg_base64')} for p in frames])
        self.assertEqual(outputs[0], outputs[1])
        limited = []
        run_worker(str(path), offline=True, offline_origin='2026-01-01T00:00:00+00:00', weights=Path('injected.onnx'),
                   session_id='same-session', max_fps=1000, max_frames=5,
                   detector=FakeDetector([Detection('car', .9, 10, 10, 15, 15)]),
                   trackers=make_trackers(), pipelined_output=True, emit=limited.append)
        frames = [p for p in limited if p['type'] == 'frame']
        self.assertEqual([p['frame_id'] for p in frames], list(range(1, 6)))
        self.assertEqual([p['objects'] for p in frames], [p['objects'] for p in outputs[0][:5]])

  def test_pipelined_worker_surfaces_output_failure_and_closes_reader(self):
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import patch
    import queue
    import time
    frames = queue.Queue()
    frames.put(CapturedFrame(1, datetime.now(timezone.utc), np.zeros((48, 64, 3), dtype=np.uint8)))
    reader = SimpleNamespace(frames=frames, errors=queue.Queue(), thread=None, start=lambda: None,
                             metrics=lambda: {'source_frames_decoded':1,'frames_replaced':0})
    closed = []
    reader.close = lambda: closed.append(True)
    def emit(payload):
        if payload['type'] == 'frame':
            raise OSError('test pipe broken')
    started = time.monotonic()
    with patch('worker.LatestFrameReader', return_value=reader):
        with self.assertRaisesRegex(RuntimeError, 'test pipe broken'):
            run_worker('rtsp://127.0.0.1:8554/alain-camera-01', offline=False,
                       weights=Path('unused.onnx'), session_id='failure', max_fps=30,
                       max_frames=1, pipelined_output=True,
                       detector=FakeDetector([]), trackers=make_trackers(), emit=emit)
    self.assertEqual(closed, [True])
    self.assertLess(time.monotonic() - started, 2)

  def test_live_rate_cap_does_not_drop_frames_just_before_deadline(self):
    import math
    import queue
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import patch

    # A 30.1-fps producer can deliver just before a 15-fps deadline. Model
    # latency is 45 ms. Use virtual time so scheduling noise cannot flake this.
    clock = SimpleNamespace(now=100.0)
    emitted = []
    class Frames:
      consumed = 0
      def get(self, timeout):
        next_at = 100.0 + self.consumed / 30.1
        if next_at > clock.now + timeout:
          clock.now += timeout
          raise queue.Empty()
        clock.now = max(clock.now, next_at)
        self.consumed = math.floor((clock.now - 100.0) * 30.1 + 1e-7) + 1
        return CapturedFrame(self.consumed, datetime.now(timezone.utc), np.zeros((48, 64, 3), dtype=np.uint8))
    reader = SimpleNamespace(frames=Frames(), errors=queue.Queue(), thread=None, start=lambda:None,
                             close=lambda:None,metrics=lambda:{'source_frames_decoded':60,'frames_replaced':0})
    def analyze(captured, *_args):
      clock.now += .045
      return SimpleNamespace(metadata={'type':'frame','frame_id':captured.frame_id,'stages_ms':{}},
                             started_at=clock.now-.045)
    def encode(analyzed):
      return analyzed.metadata
    def sleep(seconds):
      clock.now += max(seconds, 1e-6)
    with patch('worker.LatestFrameReader', return_value=reader), patch('worker.time.perf_counter', side_effect=lambda:clock.now), patch('worker.time.sleep', side_effect=sleep), patch('worker.analyze_frame', side_effect=analyze), patch('worker.encode_analyzed_frame', side_effect=encode):
      run_worker('rtsp://127.0.0.1:8554/alain-camera-01', offline=False, weights=Path('unused.onnx'),
                 session_id='rate-test', max_fps=15, max_frames=12, detector=object(), trackers={}, emit=emitted.append)
    frames = [item for item in emitted if item['type'] == 'frame']
    self.assertEqual(len(frames), 12)
    self.assertGreaterEqual(frames[-1]['inference_fps'], 14.5)
    self.assertLessEqual(frames[-1]['inference_fps'], 15.5)
    self.assertLess(clock.now - 100.0, .85)

  def test_30fps_pacing_works_with_a_coarse_windows_monotonic_clock(self):
    import math
    import queue
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import patch
    clock = SimpleNamespace(now=100.0)
    emitted = []
    class Frames:
      consumed = 0
      def get(self, timeout):
        next_at = 100.0 + self.consumed / 30.1
        if next_at > clock.now + timeout:
          clock.now += timeout
          raise queue.Empty()
        clock.now = max(clock.now, next_at)
        self.consumed = math.floor((clock.now - 100.0) * 30.1 + 1e-7) + 1
        return CapturedFrame(self.consumed, datetime.now(timezone.utc), np.zeros((1, 1, 3), dtype=np.uint8))
    reader = SimpleNamespace(frames=Frames(), errors=queue.Queue(), thread=None, start=lambda:None,
                             close=lambda:None,metrics=lambda:{'source_frames_decoded':100,'frames_replaced':0})
    def analyze(captured, *_args):
      clock.now += .020
      return SimpleNamespace(metadata={'type':'frame','frame_id':captured.frame_id,'stages_ms':{}},
                             started_at=clock.now-.020)
    def encode(analyzed):
      return analyzed.metadata
    def sleep(seconds):
      clock.now += max(seconds, 1e-6)
    with patch('worker.LatestFrameReader', return_value=reader), patch('worker.time.perf_counter', side_effect=lambda:clock.now), patch('worker.time.monotonic', side_effect=lambda:math.floor(clock.now * 64) / 64), patch('worker.time.sleep', side_effect=sleep), patch('worker.analyze_frame', side_effect=analyze), patch('worker.encode_analyzed_frame', side_effect=encode):
      run_worker('rtsp://127.0.0.1:8554/alain-camera-01', offline=False, weights=Path('injected.onnx'),
                 session_id='windows-clock', max_fps=30, max_frames=60, detector=object(), trackers={}, emit=emitted.append)
    frames = [p for p in emitted if p['type']=='frame']
    self.assertEqual(len(frames), 60)
    self.assertGreaterEqual(frames[-1]['inference_fps'], 29.5)
    self.assertLessEqual(frames[-1]['inference_fps'], 30.1)
    self.assertLess(clock.now - 100.0, 2.05)

  def test_tuned_cpu_session_reuses_output_buffers_with_real_onnx_execution(self):
    import os
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from types import SimpleNamespace
    from unittest.mock import patch
    import onnx
    from onnx import TensorProto, helper, numpy_helper
    import onnxruntime as ort
    import torch
    from cpu_runtime import configure_cpu_onnx
    import onnx_runtime

    # A tiny generated graph makes binding correctness observable without
    # downloading weights or opening media. Its output follows the input mean.
    graph = helper.make_graph([
        helper.make_node('ReduceMean', ['images'], ['mean'], keepdims=0),
        helper.make_node('Expand', ['mean', 'output_shape'], ['output0']),
    ], 'binding-check',
       [helper.make_tensor_value_info('images', TensorProto.FLOAT, [1, 3, 640, 640])],
       [helper.make_tensor_value_info('output0', TensorProto.FLOAT, [1, 84, 8400])],
       [numpy_helper.from_array(np.array([1, 84, 8400], dtype=np.int64), name='output_shape')])
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid('', 12)])
    helper.set_model_props(model, {'stride':'32', 'task':'detect', 'batch':'1', 'imgsz':'[640, 640]', 'names':"{0: 'car'}"})
    original_factory = ort.InferenceSession
    with TemporaryDirectory() as directory:
        weights = Path(directory) / 'binding-check.onnx'
        onnx.save(model, str(weights))
        detector = SimpleNamespace(_model=SimpleNamespace(predictor=None))
        with patch.dict(os.environ, {'YOLO_CONFIG_DIR': str(Path(directory) / 'settings'), 'YOLO_AUTOINSTALL': 'false', 'CUDA_VISIBLE_DEVICES': ''}):
          configure_cpu_onnx(detector, weights, threads=2)
        backend = detector._model.predictor.model
        options = backend.session.get_session_options()
        self.assertEqual(options.intra_op_num_threads, 2)
        self.assertEqual(backend.session.get_providers(), ['CPUExecutionProvider'])
        for expected in (.25, 1.5):
            output = backend(torch.full((1, 3, 640, 640), expected))[0]
            self.assertTrue(torch.allclose(output, torch.full_like(output, expected), atol=1e-5))
        self.assertIs(ort.InferenceSession, original_factory)
        # Upstream CPU tensor setup hides CUDA. Catch that regression without
        # requiring a GPU by checking the mask at provider construction time.
        create = onnx_runtime.create_session
        seen = {}
        def observed_session(path, threads, device, **kwargs):
          seen.update(device=device, mask=os.environ.get('CUDA_VISIBLE_DEVICES'))
          return create(path, threads, 'cpu')
        with patch.dict(os.environ, {'CUDA_VISIBLE_DEVICES':'-1'}), patch('onnx_runtime.create_session', side_effect=observed_session):
          onnx_runtime.configure_onnx(detector, weights, 2, 'cuda')
        self.assertEqual(seen, {'device':'cuda', 'mask':'0'})

  def test_high_entropy_jpeg_fits_api_limit_and_remains_decodable(self):
    image = np.random.default_rng(5).integers(0, 256, (4096, 960, 3), dtype=np.uint8)
    _, original = cv2.imencode('.jpg', image, [cv2.IMWRITE_JPEG_QUALITY, 75])
    self.assertGreater(original.nbytes, 1024 * 1024)
    jpeg = encode_bounded_jpeg(image)
    self.assertLessEqual(len(jpeg), 1024 * 1024)
    decoded = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
    self.assertIsNotNone(decoded)
    self.assertAlmostEqual(decoded.shape[0] / decoded.shape[1], image.shape[0] / image.shape[1], delta=.02)

  def test_jpeg_shrinks_when_quality_alone_cannot_fit(self):
    image = np.random.default_rng(6).integers(0, 256, (1024, 960, 3), dtype=np.uint8)
    jpeg = encode_bounded_jpeg(image, max_bytes=4096)
    self.assertLessEqual(len(jpeg), 4096)
    decoded = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
    self.assertLess(decoded.shape[0], image.shape[0])
    self.assertLess(decoded.shape[1], image.shape[1])

  def test_converter_top_left_is_adapted_to_center_for_otc_tracker(self):
    converted = Detection("car", 0.9, 10.0, 20.0, 8.0, 12.0)
    adapted = adapt_detection_for_tracker(converted)
    self.assertEqual((adapted.x, adapted.y, adapted.w, adapted.h), (14.0, 26.0, 8.0, 12.0))
    track = IouTracker(GetCurrentConfig(CurrentConfig(Config(track=TrackConfig()))))
    frame = DetectedFrame(no=1, occurrence=datetime.now(timezone.utc), source="synthetic", output="", detections=[adapted])
    tracked = track.track_frame(frame, count(1))
    self.assertEqual(track.active_tracks[0].bboxes[0].as_tuple(), (10.0, 20.0, 18.0, 32.0))
    self.assertEqual(tracked.detections[0].track_id, 1)


  def test_frame_contract_coordinates_tracking_and_jpeg_are_consistent(self):
    image = np.zeros((120, 200, 3), dtype=np.uint8)
    detector = FakeDetector([Detection("car", 0.91, 40, 30, 50, 40)])
    result = process_frame(
        CapturedFrame(4, datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc), image),
        detector,
        make_trackers(),
        count(1),
        "session-a",
    )
    self.assertEqual(result["type"], "frame")
    self.assertEqual(result["timestamp"], "2026-01-02T03:04:05Z")
    self.assertEqual((result["width"], result["height"]), (200, 120))
    self.assertEqual(result["objects"], [{
        "track_id": "session-a:1",
        "label": "car",
        "confidence": 0.91,
        "box": [0.2, 0.25, 0.45, 0.583333],
    }])
    jpeg = np.frombuffer(base64.b64decode(result["image_jpeg_base64"]), dtype=np.uint8)
    decoded = cv2.imdecode(jpeg, cv2.IMREAD_COLOR)
    self.assertEqual(decoded.shape, image.shape)
    self.assertTrue(np.any(decoded != image))


  def test_per_class_trackers_share_session_unique_id_generator(self):
    trackers = make_trackers()
    first = process_frame(
        CapturedFrame(1, datetime.now(timezone.utc), np.zeros((100, 100, 3), dtype=np.uint8)),
        FakeDetector([Detection("car", 0.9, 10, 10, 20, 20), Detection("person", 0.9, 60, 10, 20, 40)]),
        trackers,
        count(7),
        "s",
    )
    self.assertEqual({obj["track_id"] for obj in first["objects"]}, {"s:7", "s:8"})


  def test_iou_history_is_bounded_while_track_id_persists(self):
    trackers = make_trackers()
    ids = count(1)
    detector = FakeDetector([Detection("car", 0.95, 30, 30, 20, 20)])
    track_ids = []
    for frame_id in range(1, 75):
        result = process_frame(
            CapturedFrame(frame_id, datetime.now(timezone.utc), np.zeros((100, 100, 3), dtype=np.uint8)),
            detector,
            trackers,
            ids,
            "long-session",
        )
        track_ids.append(result["objects"][0]["track_id"])
    active = trackers["car"].active_tracks[0]
    self.assertEqual(set(track_ids), {"long-session:1"})
    self.assertTrue(all(len(getattr(active, name)) <= 64 for name in ("frame_no", "bboxes", "center", "conf", "classes")))


  def test_live_source_must_be_loopback_and_file_mode_must_be_explicit(self):
    from tempfile import TemporaryDirectory
    from pathlib import Path

    with self.assertRaisesRegex(WorkerError, 'OpenVINO requires a positive'):
        run_worker('rtsp://127.0.0.1:8554/alain-camera-01', offline=False,
                   weights=Path('unused.onnx'), session_id='invalid-threads', max_fps=30,
                   max_frames=1, engine='openvino', cpu_threads=0, detector=object(), trackers={})

    _validate_source("rtsp://127.0.0.1:8554/alain-camera-01", offline=False)
    with self.assertRaises(WorkerError):
        _validate_source("rtsp://192.0.2.10/camera", offline=False)
    with self.assertRaises(WorkerError):
        _validate_source("rtsp://127.0.0.1/cam?token=x", offline=False)
    with TemporaryDirectory() as temp:
        with self.assertRaises(WorkerError):
            _validate_source(str(__import__("pathlib").Path(temp) / "missing.mp4"), offline=True)
    with self.assertRaises(SystemExit):
        build_parser().parse_args(["--source", "rtsp://127.0.0.1/cam", "--input-file", "sample.mp4", "--session-id", "s"])


  def test_history_trimmer_caps_lists_without_changing_track_scalar_state(self):
    tracker = make_trackers()["car"]
    for i in range(70):
        frame = DetectedFrame(no=i, occurrence=datetime.now(timezone.utc), source="synthetic", output="", detections=[Detection("car", .9, 20, 20, 10, 10)])
        tracker.track_frame(frame, count(1))
    track = tracker.active_tracks[0]
    last_frame = track.last_frame
    trim_tracker_histories(tracker, limit=64)
    self.assertEqual(len(track.frame_no), 64)
    self.assertEqual(track.last_frame, last_frame)

  def test_offline_video_reader_preserves_frames_with_generated_video(self):
    from tempfile import TemporaryDirectory
    from pathlib import Path

    with TemporaryDirectory() as directory:
        path = Path(directory) / "synthetic.avi"
        writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"MJPG"), 10, (64, 48))
        if not writer.isOpened():
            self.skipTest("OpenCV MJPEG VideoWriter is unavailable on this host")
        for index in range(8):
            image = np.zeros((48, 64, 3), dtype=np.uint8)
            cv2.rectangle(image, (index, 10), (index + 10, 20), (255, 0, 0), -1)
            writer.write(image)
        writer.release()

        payloads = []
        code = run_worker(
            str(path),
            offline=True, offline_origin='2026-01-01T00:00:00+00:00',
            weights=Path("unused-injected-model.pt"),
            session_id="offline-session",
            max_fps=1000,
            max_frames=None,
            detector=FakeDetector([Detection("car", 0.9, 10, 10, 15, 15)]),
            trackers=make_trackers(),
            emit=payloads.append,
        )
        frames = [payload for payload in payloads if payload["type"] == "frame"]
        self.assertEqual(code, 0)
        self.assertEqual(len(frames), 8)
        self.assertEqual([payload["frame_id"] for payload in frames], list(range(1, 9)))
        # Throughput needs two completed results; the first is not a rate sample.
        self.assertEqual(frames[0]["inference_fps"], 0)
        self.assertTrue(all(payload["inference_fps"] > 0 for payload in frames[1:]))

        from hashlib import sha256
        from unittest.mock import patch
        from motion_tracker import MotionTracker

        model = Path(directory) / 'fixture-model.onnx'
        model.write_bytes(b'synthetic model injection')
        model_sha = sha256(model.read_bytes()).hexdigest()
        payloads.clear()
        tracker = MotionTracker(confirmed_relative_center_limit=.75)
        detector = FakeDetector([Detection("car", 0.9, 10, 10, 15, 15)])
        with patch('worker.RECORDING_MODEL_SHA256', model_sha), patch('worker._load_otvision',
                   return_value=(detector, tracker, {'device': 'cpu'})) as load:
            code = run_worker(str(path), offline=True, offline_origin='2026-01-01T00:00:00Z', weights=model,
                session_id='repaired-session', max_fps=1000, max_frames=None, engine='openvino', input_size=1280,
                tracker_profile='confirmed-relative-center', emit=payloads.append)
        self.assertEqual(code, 0)
        self.assertEqual(load.call_args.kwargs['tracker_profile'], 'confirmed-relative-center')
        self.assertEqual(load.call_args.kwargs['input_size'], 1280)
        self.assertEqual(payloads[0]['recording_analysis_profile'], {'tracker_profile': 'confirmed-relative-center',
            'input_size': 1280, 'model_sha256': model_sha, 'tracker': {'algorithm': 'motion_v2',
                'min_confidence': .27, 'min_hits': 3, 'max_lost_seconds': 1.5, 'confirmed_relative_center_limit': .75}})
        self.assertEqual([payload['frame_id'] for payload in payloads if payload['type'] == 'frame'], list(range(1, 9)))


if __name__ == "__main__":
    unittest.main()
