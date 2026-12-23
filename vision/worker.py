"""Bounded live/offline OTVision inference worker.

RTSP is opened only by an explicit ``--source`` invocation. Importing this module
does not import the model runtime or open any media source.
"""

from __future__ import annotations

import argparse
import base64
from collections import deque
import contextlib
import hashlib
import json
import logging
import math
import os
import queue
import re
import sys
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from itertools import count
from pathlib import Path
from typing import Any, Callable, Sequence
from urllib.parse import urlsplit
from source_time import MediaPresentationClock,PresentationClock,aware_origin
from uuid import UUID

import cv2
import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
DEFAULT_WEIGHTS = PROJECT_ROOT / "models" / "weights" / "yolov8n.onnx"
RECORDING_TRACKER_PROFILE = 'confirmed-relative-center'
RECORDING_MODEL_SHA256 = '7ee1f851e2320d5c77ae92794e9819665e17ebb4057098dd32bdd40d6bda9a57'
RECORDING_TRACKER_SETTINGS = {
    'algorithm': 'motion_v2', 'min_confidence': .27, 'min_hits': 3,
    'max_lost_seconds': 1.5, 'confirmed_relative_center_limit': .75,
}
CLASSES = ("person", "bicycle", "car", "motorcycle", "bus", "truck")
MAX_HISTORY = 64
MAX_JPEG_WIDTH = 960
JPEG_QUALITY = 75
MAX_JPEG_BYTES = 1024 * 1024  # Same decoded-image bound as the API supervisor.
_JSON_STDOUT = sys.stdout


class WorkerError(RuntimeError):
    """Raised when input, model setup, or inference cannot continue safely."""


@dataclass(frozen=True)
class CapturedFrame:
    frame_id: int
    timestamp: datetime
    bgr: np.ndarray
    decoded_monotonic: float | None = None
    source_time: dict[str, Any] | None = None


@dataclass(frozen=True)
class DecodedFrame:
    frame_id: int
    timestamp: datetime
    native: Any
    decoded_monotonic: float
    source_time: dict[str, Any] | None = None


def materialize_frame(frame: CapturedFrame | DecodedFrame) -> CapturedFrame:
    """Convert only the selected native frame; its AVFrame retains its buffers."""
    if isinstance(frame, CapturedFrame):
        return frame
    return CapturedFrame(frame.frame_id, frame.timestamp,
                         frame.native.to_ndarray(format='bgr24'), frame.decoded_monotonic,
                         dict(frame.source_time) if frame.source_time is not None else None)


@dataclass(frozen=True)
class AnalyzedFrame:
    metadata: dict[str, Any]
    annotated: np.ndarray | None
    started_at: float


class LatestFrameReader:
    """Use a latest-frame queue. Only a review replay may keep one spare."""

    def __init__(self, source: str, *, offline: bool, av_module: Any | None = None,
                 offline_origin: datetime | str | None = None, offline_realtime: bool = False,
                 source_epoch: str | None = None, offline_origin_kind: str = 'test',
                 simulate_live: bool = False, review_buffer: bool = False):
        self.source = source
        self.offline = offline
        self.simulate_live = simulate_live
        self.av = av_module
        if offline and offline_origin is None:
            raise WorkerError('Offline input requires an explicit offline origin; recording date is never guessed')
        if not offline and (offline_origin is not None or offline_realtime):
            raise WorkerError('Offline origin/realtime pacing require an input file')
        self.source_clock=PresentationClock(offline_origin) if offline else None
        self.media_clock=MediaPresentationClock(source_epoch or ('offline' if offline else None))
        self.offline_realtime=offline_realtime
        if offline_origin_kind not in {'test','recorded'}:
            raise WorkerError('Invalid offline origin kind')
        self.offline_origin_kind=offline_origin_kind
        if review_buffer and (not simulate_live or offline):
            raise WorkerError('Review buffering requires a simulated camera')
        self.frames: queue.Queue[CapturedFrame | DecodedFrame | object] = queue.Queue(maxsize=2 if review_buffer else 1)
        self.errors: queue.Queue[BaseException] = queue.Queue(maxsize=1)
        self.stop_event = threading.Event()
        self.ended = threading.Event()
        self.thread: threading.Thread | None = None
        self._metrics_lock = threading.Lock()
        self._decoded_count = 0
        self._replaced_count = 0

    def metrics(self) -> dict[str, int]:
        with self._metrics_lock:
            return {'source_frames_decoded': self._decoded_count,
                    'frames_replaced': self._replaced_count}

    def start(self) -> None:
        if self.thread is not None:
            raise RuntimeError("Reader already started")
        self.thread = threading.Thread(target=self._decode, name="video-decode", daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.stop_event.set()
        if self.thread is not None and self.thread is not threading.current_thread():
            self.thread.join(timeout=6.0)

    def _publish(self, item: CapturedFrame | DecodedFrame | object) -> None:
        if isinstance(item, (CapturedFrame, DecodedFrame)):
            with self._metrics_lock:
                self._decoded_count = max(self._decoded_count, item.frame_id)
        if self.offline:
            while not self.stop_event.is_set():
                try:
                    self.frames.put(item, timeout=0.1)
                    return
                except queue.Full:
                    continue
            return
        try:
            self.frames.put_nowait(item)
        except queue.Full:
            try:
                self.frames.get_nowait()
                with self._metrics_lock:
                    self._replaced_count += 1
            except queue.Empty:
                pass
            try:
                self.frames.put_nowait(item)
            except queue.Full:
                pass

    def _decode(self) -> None:
        try:
            if self.av is None:
                import av

                av_module = av
            else:
                av_module = self.av
            options = {"rtsp_transport": "tcp", "fflags": "nobuffer", "flags": "low_delay",
                       "probesize": "32768", "analyzeduration": "100000", "max_delay": "0"} if not (self.offline or self.simulate_live) else {
                           "protocol_whitelist": "file", "enable_drefs": "0"}
            with av_module.open(self.source, mode="r", options=options, timeout=(5.0, 5.0)) as container:
                if not container.streams.video:
                    raise WorkerError("Input contains no video stream")
                video_stream = container.streams.video[0]
                video_stream.thread_type = "AUTO" if self.offline else "SLICE"
                frame_id = 0
                replay_started = replay_epoch = None
                live_origin = live_started = None
                for decoded in container.decode(video_stream):
                    if self.stop_event.is_set():
                        break
                    frame_id += 1
                    source_time=self.media_clock.observe(getattr(decoded,'pts',None),getattr(decoded,'time_base',None))
                    if self.offline:
                        stamp=self.source_clock.observe(decoded.pts,decoded.time_base)
                        if replay_started is None:replay_started=time.perf_counter()
                        if self.offline_realtime:
                            remaining=replay_started+stamp.relative_seconds-time.perf_counter()
                            # Interruptible pacing, preserving every source frame. Slow
                            # inference produces measurable lag, never invented FPS.
                            if remaining>0 and self.stop_event.wait(remaining):break
                        decoded_at=time.perf_counter()
                        self._publish(CapturedFrame(frame_id,stamp.timestamp,decoded.to_ndarray(format='bgr24'),decoded_at,
                            {**source_time,'relative_seconds':stamp.relative_seconds,
                             'observation_anchor':self.source_clock.observation_anchor(
                                 source_time['epoch'],self.offline_origin_kind)}))
                    else:
                        if self.simulate_live:
                            if not source_time or (replay_epoch is not None and source_time['epoch'] != replay_epoch):
                                raise WorkerError('Simulated camera requires continuous native PTS')
                            if replay_started is None:
                                replay_started = time.perf_counter()
                                replay_epoch = source_time['epoch']
                            wait = replay_started + source_time['relative_seconds'] - time.perf_counter()
                            if wait > 0 and self.stop_event.wait(wait):
                                break
                        decoded_at=time.perf_counter()
                        # A backward wall-clock adjustment must not collapse
                        # several observations onto a single tracker timestamp.
                        # Anchor once per connection. Preserve real stalls and
                        # leave the independent camera PTS / epoch untouched.
                        if live_started is None:
                            live_started = decoded_at
                            live_origin = datetime.now(timezone.utc)
                        timestamp = live_origin + timedelta(seconds=decoded_at - live_started)
                        # Discarded live frames never need BGR conversion.
                        self._publish(DecodedFrame(frame_id,timestamp,decoded,decoded_at,source_time))
            if not self.stop_event.is_set() and not self.offline and not self.simulate_live:
                raise WorkerError("RTSP source ended unexpectedly")
        except BaseException as exc:
            if not self.stop_event.is_set():
                try:
                    self.errors.put_nowait(exc)
                except queue.Full:
                    pass
        finally:
            self.ended.set()


def _validate_source(source: str, *, offline: bool) -> None:
    if offline:
        if not Path(source).is_file():
            raise WorkerError(f"Input file does not exist: {source}")
        return
    parsed = urlsplit(source)
    try:
        port = parsed.port
    except ValueError as exc:
        raise WorkerError("RTSP source has an invalid port") from exc
    if parsed.scheme != "rtsp" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"} or port != 8554:
        raise WorkerError("RTSP source must use the local MediaMTX listener on port 8554")
    if parsed.path != "/alain-camera-01":
        raise WorkerError("RTSP source must use the configured alain-camera-01 path")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise WorkerError("RTSP source must not contain credentials, query, or fragment")


def _load_otvision(weights: Path, *, cpu_threads: int = 4, device: str = 'cpu', allow_cpu_fallback: bool = False,
                   engine: str = 'onnxruntime',
                   tracker_type: str = 'motion',
                   tracker_profile: str = 'standard',
                   detection_profile: str = 'standard',
                   input_size: int = 640,
                   input_height: int | None = None,
                   cpu_core_type: str = 'any',
                   cpu_streams: int | None = None,
                   inference_requests: int = 1,
                   onnx_use_tf32: int = 0,
                   model_factory: Callable[..., Any] | None = None) -> tuple[Any, Any, dict[str, Any]]:
    """Build real OTVision detection/tracking with an explicit inference provider."""
    if not weights.is_file():
        raise WorkerError(f"Local model weights not found: {weights}")
    if tracker_type not in {'motion','iou'}:
        raise WorkerError('Unknown tracker type')
    if cpu_core_type not in {'any','performance'} or (cpu_core_type != 'any' and (engine != 'openvino' or device != 'cpu')):
        raise WorkerError('Performance-core selection requires OpenVINO CPU')
    if detection_profile not in {'standard','accuracy'}:
        raise WorkerError('Unknown detection profile')
    if input_height is not None and (
            type(input_height) is not int or (input_height, input_size, inference_requests) != (384, 640, 1)
            or (engine, device, detection_profile) != ('openvino', 'cpu', 'standard')):
        raise WorkerError('Rectangular detection requires the serial 384 x 640 OpenVINO CPU profile')
    if input_size not in {640, 1280} or (input_size == 1280
            and (engine, device) != ('openvino', 'cpu')
            and ((engine, device) != ('onnxruntime', 'cuda') or tracker_profile != RECORDING_TRACKER_PROFILE)):
        raise WorkerError('1280 input requires OpenVINO CPU or the repaired CUDA recording profile')
    if engine == 'openvino' and (device != 'cpu' or weights.suffix.lower() != '.onnx'):
        raise WorkerError('OpenVINO requires CPU and the local ONNX model')
    if engine == 'openvino' and cpu_threads < 1:
        raise WorkerError('OpenVINO requires a positive CPU thread count')
    # These must be set before importing torch/Ultralytics. This worker is launched
    # in its own OTVision environment, so this cannot affect the API process.
    os.environ["CUDA_VISIBLE_DEVICES"] = "0" if device == 'cuda' else ""
    os.environ["YOLO_AUTOINSTALL"] = "false"
    os.environ["YOLO_CONFIG_DIR"] = str(PROJECT_ROOT / "data" / "runtime" / "ultralytics")

    import torch
    from OTVision.application.config import Config, DetectConfig, TrackConfig, YoloConfig
    from OTVision.application.detect.detected_frame_factory import DetectedFrameFactory
    from OTVision.application.get_current_config import GetCurrentConfig
    from OTVision.detect.yolo import YoloDetectionConverter, YoloFactory
    from OTVision.domain.current_config import CurrentConfig
    from OTVision.track.tracker.tracker_plugin_iou import IouTracker

    torch.set_num_threads(4)
    cv2.setNumThreads(1)
    config = Config(
        detect=DetectConfig(
            yolo_config=YoloConfig(
                weights=str(weights.resolve()),
                conf=0.25,
                iou=0.45,
                img_size=input_size,
                chunk_size=1,
                normalized=False,
            ),
            half_precision=False,
        ),
        track=replace(TrackConfig(), iou=replace(TrackConfig().iou, t_miss_max=10)),
    )
    current_config = CurrentConfig(config)
    get_config = GetCurrentConfig(current_config)
    factory = YoloFactory(get_config, YoloDetectionConverter(), DetectedFrameFactory())
    with contextlib.redirect_stdout(sys.stderr):
        detector = model_factory(factory, config.detect) if model_factory else factory.create(config.detect)
    runtime = {'runtime_backend': 'pytorch', 'execution_provider': 'PyTorchCPU',
               'requested_device': device, 'device': 'cpu', 'fallback_reason': None}
    if device == 'cuda' and weights.suffix.lower() != '.onnx':
        raise WorkerError('CUDA live inference requires the local ONNX model')
    if weights.suffix.lower() == ".pt" and hasattr(detector, "_model") and hasattr(detector._model, "to"):
        detector._model.to("cpu")
    if weights.suffix.lower() == '.onnx':
        runtime = {'runtime_backend': 'onnxruntime', 'execution_provider': 'CPUExecutionProvider',
                   'requested_device': device, 'device': 'cpu', 'fallback_reason': None}
    if engine == 'openvino':
        from openvino_runtime import configure_openvino_cpu

        with contextlib.redirect_stdout(sys.stderr):
            runtime = configure_openvino_cpu(detector, weights, cpu_threads or 4, input_size=input_size,
                                              core_type=cpu_core_type,inference_requests=inference_requests,
                                              input_height=input_height, streams=cpu_streams)
    elif weights.suffix.lower() == ".onnx" and (cpu_threads > 0 or device == 'cuda'):
        from onnx_runtime import configure_onnx

        with contextlib.redirect_stdout(sys.stderr):
            runtime = configure_onnx(detector, weights, cpu_threads or 4, device,
                                     allow_cpu_fallback=allow_cpu_fallback, input_size=input_size,
                                     use_tf32=onnx_use_tf32)
    if detection_profile == 'accuracy':
        from detection_refinement import AccuracyProfileDetector
        detector = AccuracyProfileDetector(detector)
    if tracker_type == 'motion':
        from motion_tracker import MotionTracker
        trackers = MotionTracker(max_lost_seconds=1.5, min_hits=3,
                                 min_confidence=0.25 if detection_profile == 'accuracy' else 0.27,
                                 confirmed_relative_center_limit=RECORDING_TRACKER_SETTINGS['confirmed_relative_center_limit']
                                 if tracker_profile == RECORDING_TRACKER_PROFILE else None)
        tracker_name = 'CPU motion tracker'
    else:
        trackers = {label: IouTracker(get_config) for label in CLASSES}
        tracker_name = 'OTVision IouTracker'
    return detector, trackers, {"model": "OTVision YoloFactory/YoloDetector", "tracker": tracker_name, **runtime}


def adapt_detection_for_tracker(detection: Any) -> Any:
    """OTVision's YOLO converter emits top-left x/y; IouTracker expects center x/y."""
    from OTVision.domain.detection import Detection

    return Detection(
        label=detection.label,
        conf=float(detection.conf),
        x=float(detection.x) + float(detection.w) / 2.0,
        y=float(detection.y) + float(detection.h) / 2.0,
        w=float(detection.w),
        h=float(detection.h),
    )


def trim_tracker_histories(tracker: Any, limit: int = MAX_HISTORY) -> None:
    """Keep OTC active IoU track histories bounded without changing matching state."""
    for track in tracker.active_tracks:
        for attribute in ("frame_no", "bboxes", "center", "conf", "classes"):
            values = getattr(track, attribute, None)
            if isinstance(values, list) and len(values) > limit:
                del values[:-limit]


def encode_bounded_jpeg(image: np.ndarray, *, max_bytes: int = MAX_JPEG_BYTES) -> bytes:
    """Keep every result within the IPC/API image limit without dropping frames."""
    height, width = image.shape[:2]
    if width > MAX_JPEG_WIDTH:
        image = cv2.resize(image, (MAX_JPEG_WIDTH, max(1, int(round(height * MAX_JPEG_WIDTH / width)))), interpolation=cv2.INTER_AREA)
    while True:
        for quality in (JPEG_QUALITY, 60, 45, 30):
            success, encoded = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, quality])
            if not success:
                raise WorkerError("Could not encode annotated frame")
            if encoded.nbytes <= max_bytes:
                return encoded.tobytes()
        height, width = image.shape[:2]
        if width == 1 and height == 1:
            raise WorkerError("Annotated JPEG cannot fit the result-size limit")
        image = cv2.resize(image, (max(1, int(width * 0.75)), max(1, int(height * 0.75))), interpolation=cv2.INTER_AREA)


def load_speed_tracker(calibration_path: Path | None, camera_id: str | None):
    """Load one explicit immutable experimental calibration for this worker."""
    if calibration_path is None:
        return None
    try:
        if not camera_id:
            raise ValueError('Speed calibration requires --speed-camera-id')
        UUID(camera_id)
        path=Path(calibration_path)
        if path.stat().st_size > 64*1024:
            raise ValueError('Speed calibration exceeds 64 KiB')
        calibration=json.loads(path.read_text(encoding='utf-8-sig'))
        from study_tools.speed_tracker import SpeedTracker
        return SpeedTracker(calibration)
    except (OSError,ValueError,TypeError,KeyError) as error:
        raise WorkerError(f'Invalid speed calibration: {error}') from error


def speed_frame_metadata(tracker, camera_id, captured, session_id, objects, tracking):
    """Adapt the pure engine into an explicit, non-field-accepted wire result."""
    envelope={'status':'disabled','test_only':True,'field_accepted':False,
              'calibration_id':None,'calibration_version':None,
              'measurements':[],'tracks':{},'diagnostics':[]}
    if tracker is None:
        envelope['diagnostics']=[{'reason':'calibration_missing'}]
        return envelope
    # IOU predictions have no checked observation/confirmation contract. Pass an
    # explicitly unsupported algorithm so the engine invalidates pending state.
    motion=tracking is not None and tracking.get('algorithm') in {'motion_v1','motion_v2'}
    result=tracker.observe_frame(camera_id=camera_id,session_id=session_id,
        frame_id=captured.frame_id,source_time=captured.source_time,
        boxes=[{key:value for key,value in item.items() if key!='_pixel_box'} for item in objects],
        tracking=tracking if motion else {'algorithm':'unsupported'})
    calibration=tracker.calibration
    envelope.update(status='experimental' if captured.source_time is not None and motion else 'unavailable',
        camera_id=camera_id,
        calibration_id=calibration['calibration_id'],calibration_version=calibration['version'],
        calibration_geometry_sha256=calibration['geometry_sha256'],
        calibration_calculation_sha256=calibration['calculation_sha256'],
        measurements=result['measurements'],tracks=result['tracks'],diagnostics=result['diagnostics'])
    global_failures={'source_time_missing','source_epoch_missing','source_pts_invalid',
        'source_time_base_invalid','source_time_base_conflict',
        'nonmonotonic_or_conflicting_frame','invalid_observation_payload'}
    if any(item.get('reason') in global_failures for item in result['diagnostics']):
        envelope['status']='unavailable'
    return envelope


def analyze_frame(
    captured: CapturedFrame,
    detector: Any,
    trackers: dict[str, Any],
    id_generator: Any,
    session_id: str,
    *,
    speed_tracker: Any | None = None,
    speed_camera_id: str | None = None,
    motorcycle_roi: Any | None = None,
    annotate: bool = True,
) -> AnalyzedFrame:
    from OTVision.domain.frame import DetectedFrame

    image = captured.bgr
    height, width = image.shape[:2]
    frame = {
        "data": image,
        "frame": captured.frame_id,
        "source": "live-or-file-worker-input",
        "output": "",
        "occurrence": captured.timestamp,
    }
    started = time.perf_counter()
    # _predict uses the pinned OTVision YoloDetector; avoid its preload() path,
    # which calls model.predict(source=None) and can select bundled input data.
    with contextlib.redirect_stdout(sys.stderr):
        detected = detector._predict(frame)
    predictor=getattr(getattr(detector,'_model',None),'predictor',None)
    measured=getattr(detector,'stages_ms',getattr(predictor,'stages_ms',{}))
    stages={key:round(float(value),4) for key,value in measured.items()} if isinstance(measured,dict) else {}
    if motorcycle_roi is not None:
        # Preserve the full-frame stage timings above. The extra pass is
        # measured separately and included in total frame latency.
        with contextlib.redirect_stdout(sys.stderr):
            detected, roi_stats = motorcycle_roi.apply(
                detector, frame, detected, captured.source_time,
                primary_ms=(time.perf_counter() - started) * 1000)
    tracking_started=time.perf_counter()
    eligible = [d for d in detected.detections if d.label.lower() in CLASSES]
    eligible = sorted(eligible, key=lambda detection: float(detection.conf), reverse=True)[:300]
    objects: list[dict[str, Any]] = []
    tracking = None
    result_timestamp = captured.timestamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if not isinstance(trackers, dict):
        observations = []
        for detection in eligible:
            if not all(math.isfinite(float(value)) for value in (detection.x,detection.y,detection.w,detection.h,detection.conf)):
                continue
            x1 = max(0.0,min(float(width),float(detection.x)))
            y1 = max(0.0,min(float(height),float(detection.y)))
            x2 = max(x1,min(float(width),float(detection.x)+float(detection.w)))
            y2 = max(y1,min(float(height),float(detection.y)+float(detection.h)))
            if x2 <= x1 or y2 <= y1:
                continue
            observations.append({'label':detection.label.lower(),'confidence':float(detection.conf),
                                 'box':[x1/width,y1/height,x2/width,y2/height]})
        result = trackers.update(observations, captured.frame_id, captured.timestamp, id_generator)
        result_timestamp = result.get('timestamp', result_timestamp)
        for observation in result['objects']:
            box = observation['box']
            objects.append({**observation,
                'observed':True,
                'track_id':f"{session_id}:{observation['track_id']}",
                'confidence':round(float(observation['confidence']),5),
                'box':[round(float(v),6) for v in box],
                '_pixel_box':tuple(int(round(v*extent)) for v,extent in zip(box,[width,height,width,height])),
            })
        tracking = {'algorithm':getattr(trackers,'algorithm','motion_v2'),
                    'max_lost_seconds':getattr(trackers,'max_lost_seconds',1.5),
                    'min_hits':getattr(trackers,'min_hits',3),
                    'ended_ids':[f'{session_id}:{identity}' for identity in result['ended_ids']]}
    for label in CLASSES if isinstance(trackers, dict) else ():
        class_detections = [adapt_detection_for_tracker(d) for d in eligible if d.label.lower() == label]
        class_frame = DetectedFrame(
            no=detected.no,
            occurrence=detected.occurrence,
            source=detected.source,
            output=detected.output,
            detections=class_detections,
            image=None,
        )
        tracked = trackers[label].track_frame(class_frame, id_generator)
        trim_tracker_histories(trackers[label])
        for item in tracked.detections:
            x1 = max(0.0, min(float(width), item.x - item.w / 2.0))
            y1 = max(0.0, min(float(height), item.y - item.h / 2.0))
            x2 = max(0.0, min(float(width), item.x + item.w / 2.0))
            y2 = max(0.0, min(float(height), item.y + item.h / 2.0))
            objects.append({
                "track_id": f"{session_id}:{item.track_id}",
                "label": label,
                "confidence": round(float(item.conf), 5),
                "box": [round(x1 / width, 6), round(y1 / height, 6), round(x2 / width, 6), round(y2 / height, 6)],
                "_pixel_box": (int(round(x1)), int(round(y1)), int(round(x2)), int(round(y2))),
            })

    stages['tracking']=round((time.perf_counter()-tracking_started)*1000,4)
    speed_started=time.perf_counter()
    speed=speed_frame_metadata(speed_tracker,speed_camera_id,captured,session_id,objects,tracking)
    for item in objects:
        if item['track_id'] in speed['tracks']:
            item['speed']=dict(speed['tracks'][item['track_id']])
    stages['speed']=round((time.perf_counter()-speed_started)*1000,4)
    annotation_started=time.perf_counter()
    annotated = image.copy() if annotate else None
    if annotated is not None and speed_tracker is not None:
        for name in ('gate_a','gate_b'):
            endpoints=[tuple(int(round(v*extent)) for v,extent in zip(point,(width,height)))
                       for point in speed_tracker.calibration[name]]
            cv2.line(annotated,*endpoints,(0,190,255),2)
            cv2.putText(annotated,name[-1].upper()+' TEST',endpoints[0],
                cv2.FONT_HERSHEY_SIMPLEX,.45,(0,190,255),1,cv2.LINE_AA)
        cv2.putText(annotated,'TEST ONLY - SECTION AVERAGE', (8,max(18,height-10)),
            cv2.FONT_HERSHEY_SIMPLEX,.45,(0,190,255),1,cv2.LINE_AA)
    for item in objects:
        left, top, right, bottom = item.pop("_pixel_box")
        if annotated is None:
            continue
        cv2.rectangle(annotated, (left, top), (right, bottom), (40, 220, 80), 2)
        identity = f"#{item['track_id'].rsplit(':',1)[-1]}" if item.get('confirmed',True) else 'tentative'
        caption = f"{item['label']} {identity} {item['confidence']:.2f}"
        estimate=item.get('speed',{}).get('speed_kmh')
        if estimate is not None:
            caption += f' TEST {estimate:.1f} km/h'
        cv2.putText(annotated, caption, (left, max(18, top - 6)), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (40, 220, 80), 1, cv2.LINE_AA)
    stages['annotate']=round((time.perf_counter()-annotation_started)*1000,4)
    metadata = {
        "type": "frame",
        "session_id": session_id,
        "frame_id": captured.frame_id,
        "timestamp": result_timestamp,
        "width": width,
        "height": height,
        "inference_fps": 0.0,
        "objects": objects,
        'stages_ms':stages,
        'speed':speed,
    }
    if tracking is not None:
        metadata['tracking'] = tracking
    if motorcycle_roi is not None:
        metadata['motorcycle_roi'] = roi_stats
    if captured.source_time is not None:
        metadata['source_time']=dict(captured.source_time)
    return AnalyzedFrame(metadata, annotated, started)


def analyze_metadata(*args, **kwargs):
    """Analyze an archived field frame without allocating the unused display image."""
    return analyze_frame(*args, annotate=False, **kwargs)


def encode_analyzed_frame(frame: AnalyzedFrame) -> dict[str, Any]:
    encoding_started=time.perf_counter()
    encoded = encode_bounded_jpeg(frame.annotated)
    image_base64=base64.b64encode(encoded).decode('ascii')
    stages={**frame.metadata.get('stages_ms',{}),'jpeg':round((time.perf_counter()-encoding_started)*1000,4)}
    # Includes queue wait when pipelined: this is frame processing latency,
    # not pure neural-network kernel time or a throughput estimate.
    elapsed_ms = (time.perf_counter() - frame.started_at) * 1000
    return {**frame.metadata, 'stages_ms':stages,"inference_ms": round(elapsed_ms, 3),
            "image_jpeg_base64": image_base64}


def process_frame(
    captured: CapturedFrame, detector: Any, trackers: dict[str, Any],
    id_generator: Any, session_id: str,
    *, speed_tracker: Any | None = None, speed_camera_id: str | None = None,
) -> dict[str, Any]:
    """Synchronous compatibility path using the identical analysis/encoder."""
    return encode_analyzed_frame(analyze_frame(captured, detector, trackers, id_generator, session_id,
        speed_tracker=speed_tracker,speed_camera_id=speed_camera_id))


def run_worker(
    source: str,
    *,
    offline: bool,
    weights: Path,
    session_id: str,
    max_fps: float,
    max_frames: int | None,
    cpu_threads: int = 4,
    device: str = 'cpu',
    allow_cpu_fallback: bool = False,
    engine: str = 'onnxruntime',
    opencv_threads: int = 1,
    pipelined_output: bool = False,
    tracker_type: str = 'motion',
    tracker_profile: str = 'standard',
    detection_profile: str = 'standard',
    input_size: int = 640,
    input_height: int | None = None,
    cpu_core_type: str = 'any',
    inference_requests: int = 1,
    detector: Any | None = None,
    trackers: dict[str, Any] | None = None,
    av_module: Any | None = None,
    emit: Callable[[dict[str, Any]], None] | None = None,
    study_enabled: bool = False,
    study_bundle: Path | None = None,
    study_camera_id: str | None = None,
    study_allow_unapproved_shadow: bool = False,
    study_factory: Any | None = None,
    offline_origin: datetime | str | None = None,
    offline_origin_kind: str = 'test',
    offline_realtime: bool = False,
    speed_calibration: Path | None = None,
    speed_camera_id: str | None = None,
    recording_model_sha256: str | None = None,
    recording_lookahead: bool = False,
    simulate_live: bool = False,
    live_uvh_hz: int | None = None,
    live_continuity: bool = False,
    live_preview_hz: int | None = None,
    live_divider: list[float] | None = None,
    simulate_uvh_delay_ms: int | None = None,
    stop_on_stdin: bool = False,
) -> int:
    if simulate_live and (source.startswith(('//', '\\\\')) or '://' in source):
        raise WorkerError('A simulated camera requires a local video file')
    _validate_source(source, offline=offline or simulate_live)
    if simulate_live and (offline or inference_requests != 1 or study_enabled or speed_calibration):
        raise WorkerError('A simulated camera requires the serial live test profile')
    if live_preview_hz is not None and (
            type(live_preview_hz) is not int or not 1 <= live_preview_hz <= 30 or
            offline or inference_requests != 1 or pipelined_output or study_enabled or speed_calibration):
        raise WorkerError('Preview sampling requires serial live analysis at 1-30 Hz')
    live_tracking = live_continuity or live_divider is not None
    compare_motion = simulate_live and os.environ.get('TRAFFIC_COMPARE_MOTION') == '1'
    if compare_motion and (not live_continuity or input_height is not None or pipelined_output
                           or (engine, device, input_size, tracker_type, tracker_profile, detection_profile) !=
                              ('openvino', 'cpu', 640, 'motion', 'standard', 'standard')):
        raise WorkerError('Motion comparison requires simulated square 640 OpenVINO with live continuity')
    if input_height is not None and (
            type(input_height) is not int or (input_height, input_size, inference_requests) != (384, 640, 1)
            or (engine, device, tracker_type, tracker_profile, detection_profile) !=
               ('openvino', 'cpu', 'motion', 'standard', 'standard')
            or offline or study_enabled or speed_calibration or pipelined_output):
        raise WorkerError('Rectangular detection requires serial live 384 x 640 OpenVINO CPU motion tracking')
    if type(live_continuity) is not bool or (live_tracking and
            (offline or tracker_type != 'motion' or tracker_profile != 'standard')):
        raise WorkerError('Live tracking options require the live motion tracker')
    if live_divider is not None:
        from motion_tracker import validated_divider
        try:
            live_divider = validated_divider(live_divider)
        except ValueError as error:
            raise WorkerError(str(error)) from error
    if live_uvh_hz is not None and (offline or inference_requests != 1 or live_uvh_hz not in (5,10)
            or (engine, device, tracker_type) != ('openvino','cpu','motion') or input_size not in (640,1280)):
        raise WorkerError('Live UVH requires the serial host CPU motion profile')
    if simulate_uvh_delay_ms is not None and (not simulate_live or not live_uvh_hz):
        raise WorkerError('Test delay requires a simulated camera with live estimates')
    if offline:
        if offline_origin is None:raise WorkerError('Offline input requires --offline-origin; recording date is never guessed')
        try:offline_origin=aware_origin(offline_origin)
        except ValueError as error:raise WorkerError(str(error)) from error
        if offline_origin_kind not in {'test','recorded'}:raise WorkerError('Expected test or recorded offline origin kind')
    elif offline_origin is not None or offline_realtime:
        raise WorkerError('Offline origin/realtime pacing require an input file')
    speed_tracker=load_speed_tracker(speed_calibration,speed_camera_id)
    analysis_options = ({'speed_tracker': speed_tracker, 'speed_camera_id': speed_camera_id}
                        if speed_tracker is not None else {})
    if max_fps <= 0 or (max_frames is not None and max_frames <= 0):
        raise WorkerError("max-fps and max-frames must be positive")
    if not 0 <= cpu_threads <= 16:
        raise WorkerError("cpu-threads must be between 0 (untuned diagnostic) and 16")
    if tracker_profile not in {'standard', RECORDING_TRACKER_PROFILE}:
        raise WorkerError('Unknown tracker profile')
    repaired_recording = tracker_profile == RECORDING_TRACKER_PROFILE
    if type(recording_lookahead) is not bool or (recording_lookahead and (
            not repaired_recording or not offline or offline_realtime or simulate_live
            or (engine, device, inference_requests) != ('onnxruntime', 'cuda', 1)
            or study_enabled or speed_tracker is not None)):
        raise WorkerError('Recording lookahead requires the unpaced offline CUDA recording profile')
    expected_model_sha256 = RECORDING_MODEL_SHA256
    if recording_model_sha256 is not None:
        if not repaired_recording or re.fullmatch(r'[0-9a-f]{64}', recording_model_sha256) is None:
            raise WorkerError('A local recording model digest requires the repaired tracker profile')
        expected_model_sha256 = recording_model_sha256
    if repaired_recording:
        if (not offline or (engine, device) not in {('openvino', 'cpu'), ('onnxruntime', 'cuda')}
                or input_size != 1280 or tracker_type != 'motion' or detection_profile != 'standard'
                or allow_cpu_fallback):
            raise WorkerError('The repaired tracker profile requires offline OpenVINO CPU or CUDA ONNX Runtime with '
                              '1280 input, standard motion detection and fallback disabled')
        with weights.open('rb') as handle:
            if hashlib.file_digest(handle, 'sha256').hexdigest() != expected_model_sha256:
                raise WorkerError('The repaired tracker profile requires the pinned YOLOv8m-1280 weights')
    if type(inference_requests) is not int or inference_requests not in {1,3}:
        raise WorkerError('inference-requests must be one or three')
    if inference_requests!=1 and (engine!='openvino' or device!='cpu' or input_size!=(1280 if repaired_recording else 640)
            or tracker_type!='motion' or detection_profile!='standard'):
        raise WorkerError('Three inference requests require OpenVINO CPU, the profile input size, standard detection and motion tracking')
    if device not in {'cpu', 'cuda'}:
        raise WorkerError('device must be cpu or cuda')
    if engine not in {'onnxruntime', 'openvino'} or (engine == 'openvino' and device != 'cpu'):
        raise WorkerError('Expected ONNX Runtime, or OpenVINO on CPU only')
    if tracker_type not in {'motion','iou'}:
        raise WorkerError('Unknown tracker type')
    if detection_profile not in {'standard','accuracy'}:
        raise WorkerError('Unknown detection profile')
    if detection_profile == 'accuracy' and not offline:
        raise WorkerError('Tiled inference is experimental and restricted to offline input files')
    if not 1 <= opencv_threads <= 8:
        raise WorkerError('opencv-threads must be between 1 and 8')
    if engine == 'openvino' and cpu_threads < 1:
        raise WorkerError('OpenVINO requires a positive CPU thread count')
    if cpu_core_type not in {'any','performance'} or (cpu_core_type != 'any' and (engine != 'openvino' or device != 'cpu')):
        raise WorkerError('Performance-core selection requires OpenVINO CPU')
    if detector is None or trackers is None:
        # Load PyAV's native extensions on the main thread before the model runtime
        # starts its native worker threads.
        if av_module is None:
            import av as av_module
        with contextlib.redirect_stdout(sys.stderr):
            detector, trackers, runtime = _load_otvision(weights, cpu_threads=cpu_threads, device=device,
                                                        allow_cpu_fallback=allow_cpu_fallback, engine=engine,
                                                        tracker_type=tracker_type, tracker_profile=tracker_profile,
                                                        detection_profile=detection_profile,
                                                        input_size=input_size,input_height=input_height,cpu_core_type=cpu_core_type,
                                                        inference_requests=inference_requests)
    else:
        runtime = {"model": "injected test detector", "tracker": "injected test tracker", "device": "cpu"}

    if compare_motion:
        from detection_refinement import ReplayMotorcycleROI
        analysis_options['motorcycle_roi'] = ReplayMotorcycleROI()
        trackers.configure_live(live_continuity, live_divider, experimental_heavy=True)
    elif live_tracking:
        trackers.configure_live(live_continuity, live_divider)
    log = logging.getLogger("ultralytics")
    log.addHandler(logging.StreamHandler(sys.stderr))
    log.setLevel(logging.WARNING)
    from study_classification.protocol import ProtocolWriter,MetadataHandoff
    from study_classification.pipeline import OFFLINE_TRACKER_CONFIG, TRACKER_CONFIG, StudyPipeline
    writer = ProtocolWriter(emit or _write_json_line,
                            emit_line=_write_serialized_line if emit is None else None)
    metadata_handoff=MetadataHandoff(writer)
    output = writer.write
    tracker_algorithm = getattr(trackers, 'algorithm', None)
    offline_motion_v2 = offline and tracker_algorithm == OFFLINE_TRACKER_CONFIG['algorithm']
    study_tracker_config = OFFLINE_TRACKER_CONFIG if offline_motion_v2 else TRACKER_CONFIG
    compatible_study = (
        not repaired_recording and not live_tracking and device == 'cpu' and engine == 'openvino' and tracker_type == 'motion'
        and input_size == study_tracker_config['input_size']
        and detection_profile == study_tracker_config['detection_profile']
        and tracker_algorithm == study_tracker_config['algorithm']
        and getattr(trackers, 'min_hits', None) == study_tracker_config['min_hits']
        and getattr(trackers, 'max_lost_seconds', None) == study_tracker_config['max_lost_seconds']
        and (not offline_motion_v2
             or getattr(trackers, 'min_confidence', None) == study_tracker_config['min_confidence'])
    )
    study = (study_factory or StudyPipeline)(enabled=study_enabled and compatible_study,
        manifest=study_bundle,camera_id=study_camera_id,session_id=session_id,
        detector_path=weights,offline=offline,allow_unapproved_shadow=study_allow_unapproved_shadow,
        tracker_algorithm=tracker_algorithm)
    if study_enabled and not compatible_study:
        study.close()
        study = StudyPipeline(enabled=False)
        study._health.update(enabled=True,state='error',reason='incompatible_detector_pipeline')
    initial={"type":"ready","session_id":session_id,**runtime}
    if not offline and (live_tracking or live_uvh_hz or input_height is not None):
        profile = dict(policy_id='live_motion_v1', input_size=input_size, tracker=getattr(trackers, 'config', {}))
        if compare_motion:
            profile['tracker']['motorcycle_roi'] = analysis_options['motorcycle_roi'].config
        if input_height is not None:
            profile['input_height'] = input_height
        digest = hashlib.sha256(json.dumps(profile, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        initial['live_tracking_profile'] = dict(profile, policy_sha256=digest)
    if repaired_recording:
        if device == 'cuda':
            if (runtime.get('execution_provider') != 'CUDAExecutionProvider' or runtime.get('device') != 'cuda:0'
                    or runtime.get('fallback_reason') is not None or runtime.get('use_tf32') != 0):
                raise WorkerError('Pinned recording CUDA provider and precision were not available')
            runtime_manifest = os.environ.get('ALAIN_RECORDING_RUNTIME_MANIFEST_SHA256')
            if runtime_manifest is not None:
                if re.fullmatch('[a-f0-9]{64}', runtime_manifest) is None:
                    raise WorkerError('Invalid recording CUDA runtime manifest digest')
                initial['runtime_manifest_sha256'] = runtime_manifest
            if recording_lookahead:
                initial['recording_lookahead'] = True
        tracker_config = getattr(trackers, 'config', {})
        if (any(tracker_config.get(key) != value for key, value in RECORDING_TRACKER_SETTINGS.items())
                or 'confirmed_recovery' in tracker_config or 'car_truck_continuity' in tracker_config
                or 'divider' in tracker_config or 'bus_truck_continuity' in tracker_config):
            raise WorkerError('The repaired recording tracker settings did not match the pinned profile')
        initial['recording_analysis_profile'] = {'tracker_profile': tracker_profile, 'input_size': input_size,
            'model_sha256': expected_model_sha256,
            'tracker': {key: tracker_config[key] for key in RECORDING_TRACKER_SETTINGS}}
    initial['speed']={'status':'experimental' if speed_tracker is not None else 'disabled',
        'test_only':True,'field_accepted':False,
        'calibration_id':speed_tracker.calibration['calibration_id'] if speed_tracker is not None else None}
    if offline:
        initial['time_provenance']={'mode':'source_pts','origin':offline_origin.isoformat(),
            'origin_kind':offline_origin_kind,'realtime_paced':offline_realtime,
            'policy':'strict_increasing_pts; no timestamp synthesis; recorded is a declaration, not study approval'}
    review_buffer = bool(simulate_live and live_uvh_hz == 10 and os.environ.get('TRAFFIC_UVH_REVIEW_PATH')
                         and os.environ.get('TRAFFIC_EVIDENCE_REVIEW') == '1')
    if simulate_live:
        initial['simulated_live'] = True
        if review_buffer:
            initial['review_queue_frames'] = 2
        # The mock camera starts after model setup. Do not feed the warm-up
        # image to tracking, event counting or the class worker.
        with contextlib.redirect_stdout(sys.stderr):
            detector._predict(dict(data=np.zeros((360,640,3),np.uint8), frame=0,
                source='live-or-file-worker-input', output='', occurrence=datetime.now(timezone.utc)))
    if study_enabled:initial['study_classification']=study.snapshot()
    output(initial)
    def study_metadata():
        try:
            metadata_handoff.pump()
            for assessment in study.poll_results():metadata_handoff.offer(assessment)
        except Exception as error:
            # A malformed/failed classifier result must not kill generic
            # detection, tracking, JPEG output or generic persistence.
            if hasattr(study,'_health'):
                study._health.update(state='degraded',reason='classifier_metadata_error',error_type=type(error).__name__)

    # setNumThreads is process-wide and not thread-safe. Configure it once,
    # before either the decoder or optional publisher starts.
    cv2.setNumThreads(opencv_threads)
    publisher = None
    if pipelined_output:
        from frame_publisher import FramePublisher

        publisher = FramePublisher(encode_analyzed_frame, output)

    reader = LatestFrameReader(source, offline=offline, av_module=av_module,
        offline_origin=offline_origin,offline_realtime=offline_realtime,offline_origin_kind=offline_origin_kind,
        source_epoch=f'{session_id}:source' if offline else None, simulate_live=simulate_live,
        **({'review_buffer': True} if review_buffer else {}))
    # One generator across all class-specific trackers prevents duplicate IDs.
    ids = count(1)
    last_inference_started = 0.0
    completed_times: deque[float] = deque(maxlen=20)
    emitted = 0
    next_preview = 0.0
    picture_probe = None
    if not offline:
        from vision.picture_quality import PictureProbe
        picture_probe = PictureProbe()
    completed_normally = False
    frame_iterator = None
    live = None
    stopping = threading.Event()
    try:
        if live_uvh_hz:
            try:
                from vision.live_uvh import LiveUVH
                mock = None
                if simulate_uvh_delay_ms is not None:
                    from vision.live_uvh import DelayDetector
                    mock = DelayDetector(simulate_uvh_delay_ms)
                live = LiveUVH(PROJECT_ROOT, session_id, output, hz=live_uvh_hz, detector=mock,
                               simulate_live=simulate_live)
                live.start()
                if simulate_live:
                    # Benchmark steady state. The real camera never waits for CUDA.
                    deadline = time.monotonic()+155
                    while not live.ready.wait(.1) and not live.finished.is_set() and time.monotonic()<deadline:
                        pass
            except Exception:
                live = None
                output(dict(type='live_uvh',session_id=session_id,state='unavailable',
                            updates=[],metrics={},error='startup_failed'))
        if stop_on_stdin:
            def read_stop():
                try:
                    os.read(0,16)
                finally:
                    stopping.set()
            threading.Thread(target=read_stop, daemon=True, name='capture-stop').start()
        reader.start()
        if inference_requests!=1:
            from async_inference import ordered_frames
            frame_iterator=ordered_frames(reader,detector,max_frames,max_fps,materialize=materialize_frame)
        elif recording_lookahead:
            from recording_lookahead import recording_frames
            frame_iterator = recording_frames(reader, detector, max_frames, stopping, publisher)
        while max_frames is None or emitted < max_frames:
            if stopping.is_set():
                break
            if publisher is not None:
                publisher.raise_if_failed()
            try:
                error = reader.errors.get_nowait()
            except queue.Empty:
                error = None
            if error is not None:
                raise WorkerError(f"Video reader failed: {type(error).__name__}: {error}") from error
            if last_inference_started and (frame_iterator is None or recording_lookahead):
                # Keep the serial admission cap even with an input ready ahead
                # of time. OpenVINO async requests have their own pacing.
                # Python 3.12's Windows monotonic clock uses GetTickCount64
                # (~15.6 ms). perf_counter uses high-resolution QueryPerformanceCounter.
                remaining = (1.0 / max_fps) - (time.perf_counter() - last_inference_started)
                if remaining > 0:
                    time.sleep(min(0.25, remaining))
                    continue
            if frame_iterator is not None:
                try:
                    item,frame_detector,started_at,conversion_ms=next(frame_iterator)
                except StopIteration:
                    break
                decode_age_ms=max(0.,(time.perf_counter()-item.decoded_monotonic)*1000) if item.decoded_monotonic is not None else None
                inference_started=time.perf_counter()
                analyzed=analyze_frame(item,frame_detector,trackers,ids,session_id,**analysis_options)
                if started_at is not None:
                    analyzed=replace(analyzed,started_at=started_at)
            else:
                # Wait before taking a frame, leaving the decoder free to replace
                # its oldest queued frame. Dropping a frame just before the deadline can
                # turn a 15-fps cap on a 30-fps source into only 10-fps processing.
                try:
                    item = reader.frames.get(timeout=0.25)
                except queue.Empty:
                    if reader.thread is not None and not reader.thread.is_alive():
                        try:
                            error = reader.errors.get_nowait()
                        except queue.Empty:
                            error = None
                        if error:
                            raise WorkerError(f"Video reader failed: {type(error).__name__}: {error}") from error
                        if offline or simulate_live:
                            break
                        raise WorkerError("RTSP source stopped producing frames")
                    continue
                conversion_started=time.perf_counter()
                item=materialize_frame(item)
                conversion_ms=(time.perf_counter()-conversion_started)*1000
                decode_age_ms=max(0.,(time.perf_counter()-item.decoded_monotonic)*1000) if item.decoded_monotonic is not None else None
                inference_started = time.perf_counter()
                analyzed=analyze_frame(item,detector,trackers,ids,session_id,**analysis_options)
            # The study sidecar reads immutable observation metadata and copies
            # pixels only from the original source, never the annotated JPEG.
            if live is not None:
                live.submit_frame(item.bgr, analyzed.metadata)
            if study_enabled:
                study.submit_frame(item.bgr,analyzed.metadata)
                study_metadata()
                if emitted % 15 == 0:
                    writer.submit_metadata({'type':'status','session_id':session_id,
                        'study_classification':study.snapshot(),'protocol':writer.snapshot()})
            if picture_probe is not None:
                analyzed.metadata['picture_signal'] = picture_probe.sample(item.bgr)
            if simulate_live:
                # Local test runner and worker share the same performance
                # counter. Do not infer transport latency from UTC corrections.
                analyzed.metadata['simulated_decode_clock'] = item.decoded_monotonic
            analyzed.metadata.update(reader.metrics())
            analyzed.metadata['decode_age_ms']=round(decode_age_ms,4) if decode_age_ms is not None else None
            analyzed.metadata['stages_ms']['decode_conversion']=round(conversion_ms,4)
            if publisher is not None:
                publisher.submit(analyzed)
            else:
                # Decouple image transport from the observation stream. Never
                # send old pixels with newer tracks or skip a persistence update.
                now = time.perf_counter()
                if live_preview_hz and now < next_preview:
                    result = dict(analyzed.metadata, preview_omitted=True,
                                  inference_ms=round((now-analyzed.started_at)*1000, 3))
                    result['stages_ms']['jpeg'] = 0.0
                else:
                    result = encode_analyzed_frame(analyzed)
                    if live_preview_hz:
                        next_preview = now + 1/live_preview_hz
            emitted += 1
            last_inference_started = inference_started
            if publisher is None:
                completed_times.append(time.perf_counter())
                result["inference_fps"] = round((len(completed_times) - 1) / max(completed_times[-1] - completed_times[0], 1e-6), 3) if len(completed_times) > 1 else 0.0
                output(result)
        completed_normally = True
    finally:
        if live is not None:
            live.close()
        try:
            try:
                if frame_iterator is not None:
                    frame_iterator.close()
            finally:
                try:study.close()
                except Exception:pass
                if study_enabled:
                    study_metadata()
                if publisher is not None:
                    if completed_normally:
                        publisher.close()
                    else:
                        publisher.abort()
        finally:
            reader.close()
        if study_enabled:
            writer.submit_metadata({'type':'status','session_id':session_id,
                'study_classification':study.snapshot(),'protocol':writer.snapshot()})
            writer.flush(timeout=.5)
            metadata_handoff.pump()
            writer.flush(timeout=.5)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Live OTVision vehicle/person detection and tracking worker")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--source", help="Loopback RTSP input, e.g. rtsp://127.0.0.1:8554/alain-camera-01")
    source.add_argument("--input-file", help="Explicit offline video input")
    source.add_argument("--simulate-live", help="Test-only local file, paced by PTS with live frame replacement")
    parser.add_argument('--live-preview-hz', type=int, help='Maximum annotated previews per second, keep all observations')
    parser.add_argument('--live-uvh-hz', type=int, choices=(5,10))
    parser.add_argument('--live-continuity', action='store_true',
                        help='Allow unique high-overlap bus/truck matches for recently confirmed live tracks')
    parser.add_argument('--live-divider', nargs=4, type=float, metavar=('X1', 'Y1', 'X2', 'Y2'),
                        help='Normalized live road median endpoints to isolate opposite carriageways')
    parser.add_argument('--simulate-uvh-delay-ms', type=int)
    parser.add_argument('--stop-on-stdin', action='store_true')
    parser.add_argument('--offline-origin',help='Required for files: explicit ISO timezone-aware calendar origin; unknown dates use a declared test clock')
    parser.add_argument('--offline-origin-kind',choices=['test','recorded'],default='test',help='Calendar provenance declaration, never survey approval')
    parser.add_argument('--realtime',action='store_true',help='Pace file replay by source PTS; preserve frames and report any processing lag')
    parser.add_argument("--weights", type=Path, default=DEFAULT_WEIGHTS)
    parser.add_argument("--session-id", required=True)
    parser.add_argument("--max-fps", type=float, default=30.0)
    parser.add_argument("--cpu-threads", type=int, default=4, help="ONNX CPU threads; 0 uses upstream defaults for diagnostics")
    parser.add_argument('--device', choices=['cpu', 'cuda'], default='cpu')
    parser.add_argument('--engine', choices=['onnxruntime', 'openvino'], default='onnxruntime')
    parser.add_argument('--tracker', choices=['motion','iou'], default='motion')
    parser.add_argument('--tracker-profile', choices=['standard', RECORDING_TRACKER_PROFILE], default='standard',
                        help='Use the pinned offline YOLOv8m-1280 recording tracker profile')
    parser.add_argument('--recording-model-sha256', help='Verified digest of a locally exported YOLOv8m-1280 recording model')
    parser.add_argument('--recording-lookahead', action='store_true',
                        help='Prepare one offline CUDA 1280 recording frame ahead on the CPU')
    parser.add_argument('--detection-profile', choices=['standard','accuracy'], default='standard')
    parser.add_argument('--input-size',type=int,choices=[640,1280],default=640)
    parser.add_argument('--input-height', type=int, choices=[384],
                        help='Opt into a static 384 x 640 live ONNX detector with --input-size 640')
    parser.add_argument('--opencv-threads', type=int, default=1)
    parser.add_argument('--cpu-core-type',choices=['any','performance'],default='any')
    parser.add_argument('--inference-requests',type=int,choices=[1,3],default=1,
                        help='CPU OpenVINO owned requests; three overlaps inference with ordered tracking')
    parser.add_argument('--pipelined-output', action='store_true', help='Overlap ordered JPEG output with detection; retain every analyzed result')
    parser.add_argument('--allow-cpu-fallback', action='store_true', help='Allow explicitly reported CPU fallback if CUDA fails')
    parser.add_argument("--max-frames", type=int, help="Stop after this many sampled frames; intended for offline verification")
    parser.add_argument('--study-classification',action='store_true',help='Optional separate study classifier; requires a verified local bundle')
    parser.add_argument('--study-bundle',type=Path)
    parser.add_argument('--study-camera-id')
    parser.add_argument('--speed-calibration',type=Path,help='Explicit draft/test-only gate calibration JSON; disabled by default')
    parser.add_argument('--speed-camera-id',help='Registered camera UUID for the explicit speed calibration')
    parser.add_argument('--study-unapproved-offline-shadow',action='store_true',help='Offline diagnostics only; cannot emit approved study classes')
    return parser


def _write_json_line(payload: dict[str, Any]) -> None:
    _write_serialized_line(json.dumps(payload, separators=(",", ":"), allow_nan=False) + "\n")


def _write_serialized_line(line: str) -> None:
    """Write a complete JSONL line already bounded by ProtocolWriter."""
    _JSON_STDOUT.write(line)
    _JSON_STDOUT.flush()


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    offline = args.input_file is not None
    source = args.input_file if offline else args.simulate_live or args.source
    from study_classification.live_uvh_lock import gpu_reservation
    reserve = gpu_reservation(PROJECT_ROOT) if offline and args.device=='cuda' else contextlib.nullcontext()
    try:
        with reserve:
            return run_worker(
                source,
                offline=offline,
                simulate_live=args.simulate_live is not None,
                live_uvh_hz=args.live_uvh_hz, simulate_uvh_delay_ms=args.simulate_uvh_delay_ms,
                live_continuity=args.live_continuity, live_divider=args.live_divider,
                live_preview_hz=args.live_preview_hz,
                stop_on_stdin=args.stop_on_stdin,
                offline_origin=args.offline_origin,offline_origin_kind=args.offline_origin_kind,
                offline_realtime=args.realtime,
                weights=args.weights,
                session_id=args.session_id,
                max_fps=args.max_fps,
                max_frames=args.max_frames,
                cpu_threads=args.cpu_threads,
                device=args.device,
                allow_cpu_fallback=args.allow_cpu_fallback,
                engine=args.engine,
                opencv_threads=args.opencv_threads,
                pipelined_output=args.pipelined_output,
                tracker_type=args.tracker,
                tracker_profile=args.tracker_profile,
                recording_model_sha256=args.recording_model_sha256,
                recording_lookahead=args.recording_lookahead,
                detection_profile=args.detection_profile,
                input_size=args.input_size,
                input_height=args.input_height,
                cpu_core_type=args.cpu_core_type,
                inference_requests=args.inference_requests,
                study_enabled=args.study_classification,study_bundle=args.study_bundle,
                study_camera_id=args.study_camera_id,
                study_allow_unapproved_shadow=args.study_unapproved_offline_shadow,
                speed_calibration=args.speed_calibration,speed_camera_id=args.speed_camera_id,
            )
    except Exception as exc:
        print(f"worker error: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())



