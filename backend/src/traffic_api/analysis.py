"""Supervise the live OpenTrafficCam inference worker."""

from __future__ import annotations

import base64
import binascii
import copy
import json
import logging
import math
import os
import subprocess
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from traffic_api.picture_quality import PICTURE_SIGNALS, PictureQuality
from traffic_api.live_profile import ROOT, worker_environment


_MAX_MESSAGE_BYTES = 2 * 1024 * 1024
_MAX_JPEG_BYTES = 1024 * 1024
_MAX_OBJECTS = 300


class CaptureStartBlocked(RuntimeError):
    """Previous session has not crossed its local journal fence."""

    code = 'prior_session_close_pending'


class AnalysisSupervisor:
    """Keep one explicitly requested live inference process supervised.

    ``open`` creates only an idle watchdog. The worker is spawned after
    ``start`` and only while ``source_available`` reports a live camera stream.
    Worker stdout is a bounded JSON-lines protocol; only its newest valid JPEG
    and metadata are retained in memory.
    """

    def __init__(
        self,
        python_path: str | Path,
        worker_path: str | Path,
        weights_path: str | Path,
        source_url: str,
        log_dir: str | Path,
        source_available: Callable[[], bool],
        *,
        max_fps: int = 5,
        cpu_threads: int = 4,
        cpu_core_type: str = 'any',
        opencv_threads: int = 1,
        pipelined_output: bool = False,
        requested_engine: str = "onnxruntime",
        requested_device: str = "cpu",
        allow_cpu_fallback: bool = False,
        tracker: str = 'motion',
        detection_profile: str = 'standard',
        input_size: int = 640,
        input_height: int | None = None,
        review_evidence: bool = False,
        inference_requests: int = 1,
        frame_consumer: Callable[[dict[str, Any]], Any] | None = None,
        session_consumer: Callable[[str, str], Any] | None = None,
        session_close_status: Callable[[], dict[str, Any]] | None = None,
        process_factory: Callable[..., Any] = subprocess.Popen,
        job_factory: Callable[[Any], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        retry_initial_seconds: float = 1.0,
        retry_max_seconds: float = 30.0,
        startup_timeout_seconds: float = 90.0,
        stale_timeout_seconds: float = 30.0,
        frame_ttl_seconds: float = 8.0,
        healthy_reset_seconds: float = 30.0,
        poll_interval_seconds: float = 0.2,
        terminate_timeout_seconds: float = 2.0,
        study_enabled: bool = False,
        study_bundle: Path | None = None,
        study_camera_id: str | None = None,
        assessment_consumer: Callable[[dict[str, Any]], Any] | None = None,
        study_context_consumer: Callable[..., bool] | None = None,
        speed_calibration: Path | None = None,
        speed_camera_id: str | None = None,
    ) -> None:
        if type(inference_requests) is not int or inference_requests not in {1, 3}:
            raise ValueError('inference_requests must be 1 or 3')
        if inference_requests == 3 and (
                requested_engine != 'openvino' or requested_device != 'cpu'
                or input_size != 640 or detection_profile != 'standard' or tracker != 'motion'):
            raise ValueError('Three inference requests require OpenVINO CPU, 640 input, standard profile, and motion tracker')
        if max_fps <= 0:
            raise ValueError("max_fps must be positive")
        if not 1 <= cpu_threads <= 16:
            raise ValueError("cpu_threads must be between 1 and 16")
        if not 1 <= opencv_threads <= 8:
            raise ValueError("opencv_threads must be between 1 and 8")
        if requested_device not in {"cpu", "cuda"}:
            raise ValueError("requested_device must be 'cpu' or 'cuda'")
        if requested_engine not in {"onnxruntime", "openvino"}:
            raise ValueError("requested_engine must be 'onnxruntime' or 'openvino'")
        if requested_engine == "openvino" and requested_device != "cpu":
            raise ValueError("OpenVINO currently requires requested_device='cpu'")
        if cpu_core_type not in {'any', 'performance'} or (cpu_core_type != 'any' and
                (requested_engine != 'openvino' or requested_device != 'cpu')):
            raise ValueError('Performance-core selection requires OpenVINO CPU')
        if tracker not in {'motion', 'iou'}:
            raise ValueError('Unknown tracking algorithm')
        if detection_profile != 'standard':
            raise ValueError('Only the validated single-pass profile is available for live analysis')
        if input_size not in {640,1280} or (input_size != 640 and (requested_engine != 'openvino' or requested_device != 'cpu')):
            raise ValueError('1280 input requires the OpenVINO CPU runtime')
        if input_height is not None and (type(input_height) is not int or input_height != 384
                or (input_size, requested_engine, requested_device, tracker, inference_requests)
                != (640, 'openvino', 'cpu', 'motion', 1)
                or study_enabled or speed_calibration is not None or pipelined_output):
            raise ValueError('384x640 requires serial OpenVINO CPU motion tracking without calibration')
        if retry_initial_seconds <= 0 or retry_max_seconds < retry_initial_seconds:
            raise ValueError("Retry delays must be positive and max >= initial")
        if min(
            startup_timeout_seconds,
            stale_timeout_seconds,
            frame_ttl_seconds,
            poll_interval_seconds,
        ) <= 0:
            raise ValueError("Timeouts and poll interval must be positive")

        self.python_path = Path(python_path)
        self.worker_path = Path(worker_path)
        self.weights_path = Path(weights_path)
        self.source_url = source_url
        self.log_dir = Path(log_dir)
        self.source_available = source_available
        self.max_fps = max_fps
        self.cpu_threads = cpu_threads
        self.cpu_core_type = cpu_core_type
        self.opencv_threads = opencv_threads
        self.pipelined_output = bool(pipelined_output)
        self.requested_engine = requested_engine
        self.requested_device = requested_device
        self.allow_cpu_fallback = bool(allow_cpu_fallback)
        self.tracker = tracker
        self.detection_profile = detection_profile
        self.input_size = input_size
        self.input_height = input_height
        self.review_evidence = review_evidence
        self.inference_requests = inference_requests
        self._speed_calibration = Path(speed_calibration) if speed_calibration else None
        self._speed_camera_id = speed_camera_id
        # These listeners only enqueue metadata. They must never perform DB or
        # image I/O while the supervisor lock is held.
        self._frame_consumer = frame_consumer
        from study_classification.handoff import AssessmentHandoff
        self._study_requested=bool(study_enabled)
        self._study_bundle=Path(study_bundle) if study_bundle else None
        self._study_camera_id=study_camera_id
        self._study_active=bool(study_enabled and study_bundle and study_camera_id and callable(assessment_consumer)
            and requested_device=='cpu' and requested_engine=='openvino' and tracker=='motion' and input_size==640)
        self._study_context_consumer=study_context_consumer
        self._study_context_queued=False
        self._study_draining=None
        self._study_handoff=AssessmentHandoff(assessment_consumer,camera_id=study_camera_id,
                                             persistence_mode=callable(study_context_consumer))
        self._study_status={'enabled':bool(study_enabled),'ready':False,
            'state':'awaiting_bundle' if self._study_active else 'blocked' if study_enabled else 'disabled',
            'reason':'awaiting_verified_bundle' if self._study_active else 'phase5_handoff_and_camera_required' if study_enabled else 'disabled_by_default'}
        self._session_consumer = session_consumer
        self._session_close_status = session_close_status
        self._unaccepted_close: tuple[str, str] | None = None

        self._process_factory = process_factory
        from traffic_api.live_uvh_preview import LivePreview
        self._live = LivePreview()
        self._live.input_height = input_height
        self._job_factory = job_factory
        self._clock = clock
        self._retry_initial = retry_initial_seconds
        self._retry_max = retry_max_seconds
        self._startup_timeout = startup_timeout_seconds
        self._stale_timeout = stale_timeout_seconds
        self._frame_ttl = frame_ttl_seconds
        self._healthy_reset = healthy_reset_seconds
        self._poll_interval = poll_interval_seconds
        self._terminate_timeout = terminate_timeout_seconds

        self._lock = threading.RLock()
        self._action_lock = threading.RLock()
        self._wake = threading.Event()
        self._shutdown = False
        self._fatal_error = False
        self._thread: threading.Thread | None = None
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._process: Any | None = None
        self._job: Any | None = None

        self._desired_running = False
        self._state = "stopped"
        self._session_id: str | None = None
        self._worker_ready = False
        self._worker_ready_monotonic: float | None = None
        self._process_started_monotonic: float | None = None
        self._last_frame_id = -1
        self._last_frame_at: datetime | None = None
        self.preview_hz = None
        self._preview_at = None
        self._latest_stats = {}
        self._last_frame_monotonic: float | None = None
        self._last_frame: dict[str, Any] | None = None
        self._last_error: str | None = None
        self._next_retry_at: datetime | None = None
        self._next_retry_monotonic: float | None = None
        self._restart_count = 0
        self._frames_processed = 0
        self._inference_ms: float | None = None
        self._inference_fps: float | None = None
        self._healthy_since: float | None = None
        self._runtime_backend: str | None = None
        self._execution_provider: str | None = None
        self._device = "unknown"
        self._fallback_reason: str | None = None
        self._runtime_properties: dict[str, Any] | None = None
        self._retry_delay = retry_initial_seconds

    def open(self) -> dict[str, Any]:
        """Start an idle watchdog thread without starting the worker."""
        with self._action_lock:
            with self._lock:
                if self._thread is None or not self._thread.is_alive():
                    self._shutdown = False
                    self._thread = threading.Thread(
                        target=self._watchdog_loop,
                        name="traffic-analysis-watchdog",
                        daemon=True,
                    )
                    self._thread.start()
                return self._snapshot_locked()

    def start(self) -> dict[str, Any]:
        """Explicitly request inference; repeated calls are idempotent."""
        with self._action_lock:
            self.open()
            with self._lock:
                self._require_capture_admission_locked()
                if not self._desired_running or self._fatal_error:
                    self._desired_running = True
                    self._fatal_error = False
                    self._state = "starting"
                    self._last_error = None
                    self._next_retry_at = None
                    self._next_retry_monotonic = None
                    self._retry_delay = self._retry_initial
                    self._reset_process_metrics_locked()
                self._wake.set()
                return self._snapshot_locked()

    def stop(self) -> dict[str, Any]:
        """Clear intent and latest image before stopping the owned worker."""
        with self._action_lock:
            with self._lock:
                self._desired_running = False
                self._fatal_error = False
                self._state = "stopped"
                self._last_error = None
                self._next_retry_at = None
                self._next_retry_monotonic = None
                process = self._process
                self._study_draining=(process,self._session_id)
                self._process = None
                job = self._job
                self._job = None
                readers = (self._stdout_thread, self._stderr_thread)
                self._notify_session_end_locked(self._session_id, 'stopped',reset_handoff=False)
                self._session_id = None
                self._reset_process_metrics_locked()
                self._wake.set()
            self._terminate_owned_process(process)
            self._close_job(job)
            self._join_readers(readers)
            self._study_handoff.drain(timeout=.5)
            with self._lock:
                self._live.finish()
                self._study_draining=None
                self._study_handoff.reset()
                self._study_context_queued=False
                return self._snapshot_locked()

    def configure_live_classes(self, enabled, store, *, divider=None, camera_id=None,
                               continuity=False, preview_hz=None):
        with self._action_lock, self._lock:
            if self._desired_running or self._process is not None:
                raise ValueError('Stop the camera before changing live estimates')
            if (enabled or divider is not None or continuity or preview_hz is not None) and (
                    (self.requested_engine, self.requested_device, self.tracker, self.inference_requests)
                    != ('openvino', 'cpu', 'motion', 1) or self.input_size not in (640, 1280)):
                raise ValueError('Live estimates require the serial CPU OpenVINO 640 or 1280 motion profile')
            if (divider is not None or continuity or preview_hz is not None) and (
                    self._study_requested or self._speed_calibration is not None):
                raise ValueError('Custom tracking and preview settings require an uncalibrated live profile')
            if preview_hz is not None and self.pipelined_output:
                raise ValueError('Preview sampling requires serial image output')
            if preview_hz is not None and (type(preview_hz) is not int or not 1 <= preview_hz <= 30):
                raise ValueError('Use an integer preview rate from 1 to 30')
            if divider is not None:
                if (not isinstance(divider, (list, tuple)) or len(divider) != 4
                        or any(type(v) not in (int, float) or not 0 <= v <= 1 for v in divider)
                        or math.dist(divider[:2], divider[2:]) < .05):
                    raise ValueError('Set two distinct normalized points at least 0.05 apart')
                if not camera_id or str(UUID(camera_id)) != camera_id:
                    raise ValueError('Select the registered camera for this divider')
            self._live.divider = list(divider) if divider is not None else None
            self._live.divider_camera_id = camera_id if divider is not None else None
            self._live.continuity = continuity
            self._live.input_size = self.input_size
            self.preview_hz = self._live.preview_hz = preview_hz
            self._live.enabled = enabled
            self._live.store = store

    def bind_live_camera(self, camera_id):
        with self._lock:
            if self._live.divider_camera_id and camera_id != self._live.divider_camera_id:
                raise ValueError('Clear or reset the divider for the selected camera before starting')
            if self._live.enabled:
                self._live.store.bind_camera(camera_id)
            self._live.camera_id = camera_id

    def live_classes(self, *, after_session=None, after_revision=None, totals_only=False):
        with self._lock:
            process = self._process if self._live.enabled else None
        try:
            available = process is not None and process.poll() is None and self.source_available()
        except Exception:
            available = False
        with self._lock:
            fresh = (available and process is self._process and self._desired_running
                     and self._last_frame_monotonic is not None
                     and self._clock()-self._last_frame_monotonic <= self._frame_ttl)
            preview = self._live.snapshot(fresh, after_session=after_session,
                                          after_revision=after_revision, totals_only=totals_only)
            preview['preview_hz'] = self.preview_hz
            if not self._live.enabled:
                preview['session_id'] = self._session_id
                if self._session_id:
                    preview['picture_quality'] = self._live.picture.snapshot()
            return preview

    def bind_study_camera(self,camera_id):
        """Called only after explicit Start pins a registered camera."""
        from study_classification.contracts import canonical_uuid
        canonical_uuid(camera_id)
        with self._action_lock,self._lock:
            self._require_capture_admission_locked()
            if self._desired_running or self._process is not None:
                raise ValueError('Cannot rebind study camera while analysis is running')
            self._study_camera_id=camera_id
            self._study_handoff.camera_id=camera_id
            self._study_active=bool(self._study_requested and self._study_bundle
                and callable(self._study_handoff.consumer) and callable(self._study_context_consumer)
                and self.requested_device=='cpu' and self.requested_engine=='openvino'
                and self.tracker=='motion' and self.input_size==640)
            self._study_status.update(state='awaiting_bundle' if self._study_active else 'blocked',ready=False,
                reason='awaiting_verified_bundle' if self._study_active else 'phase5_handoff_and_camera_required')

    def bind_speed_camera(self, camera_id):
        from uuid import UUID
        identity = str(UUID(str(camera_id)))
        with self._action_lock, self._lock:
            self._require_capture_admission_locked()
            if self._desired_running or self._process is not None:
                raise RuntimeError('Stop analysis before changing speed camera')
            self._speed_camera_id = identity

    def restart(self) -> dict[str, Any]:
        """Stop the current worker and request a fresh session."""
        with self._action_lock:
            self.stop()
            return self.start()

    def close(self) -> dict[str, Any]:
        """Stop inference and join the watchdog thread."""
        with self._action_lock:
            self.stop()
            with self._lock:
                self._shutdown = True
                self._wake.set()
                thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(1.0, self._terminate_timeout + 1.0))
        with self._lock:
            if self._thread is thread and (thread is None or not thread.is_alive()):
                self._thread = None
            return self._snapshot_locked()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self._snapshot_locked()

    def latest(
        self,
        after_session: str | None = None,
        after_frame_id: int | None = None,
    ) -> dict[str, Any]:
        """Return status and a fresh frame, unless the caller already has it."""
        try:
            source_is_available = bool(self.source_available())
        except Exception:
            source_is_available = False
        with self._lock:
            process = self._process
        process_is_alive = False
        if process is not None:
            try:
                process_is_alive = process.poll() is None
            except Exception:
                process_is_alive = False
        with self._lock:
            frame = self._last_frame
            fresh = (
                self._desired_running
                and source_is_available
                and process_is_alive
                and process is self._process
                and self._session_id is not None
                and frame is not None
                and frame.get("session_id") == self._session_id
                and self._preview_at is not None
                and self._clock() - self._preview_at <= self._frame_ttl
            )
            unchanged = bool(
                fresh
                and frame is not None
                and after_session == self._session_id
                and after_frame_id == frame.get("frame_id")
            )
            return {
                "status": self._snapshot_locked(),
                "frame": copy.deepcopy(frame) if fresh and frame is not None and not unchanged else None,
                "unchanged": unchanged,
            }

    def _snapshot_locked(self) -> dict[str, Any]:
        process = self._process
        try:
            pid = process.pid if process is not None else None
        except Exception:
            pid = None
        age_ms = None
        if self._preview_at is not None:
            age_ms = max(0, int((self._clock() - self._preview_at) * 1000))
        return {
            "desired_running": self._desired_running,
            **self._close_snapshot_locked(),
            "state": self._state,
            "pid": pid,
            "session_id": self._session_id,
            "last_frame_at": self._iso(self._last_frame_at),
            "last_error": self._last_error,
            "restart_count": self._restart_count,
            "frames_processed": self._frames_processed,
            "inference_ms": self._inference_ms,
            "inference_fps": self._inference_fps,
            "model": self.weights_path.stem.replace('yolov8', 'YOLOv8') + (' (ONNX)' if self.weights_path.suffix.lower() == '.onnx' else ''),
            "tracker": 'CPU motion tracker' if self.tracker == 'motion' else 'OpenTrafficCam IoU',
            'requested_tracker':self.tracker,
            'detection_profile': self.detection_profile,
            'input_size':self.input_size,
            **({'input_height':self.input_height} if self.input_height else {}),
            **({'review_evidence':True} if self.review_evidence else {}),
            "requested_device": self.requested_device,
            "requested_engine": self.requested_engine,
            "runtime_backend": self._runtime_backend,
            "execution_provider": self._execution_provider,
            "device": self._device,
            "fallback_reason": self._fallback_reason,
            "runtime_properties": copy.deepcopy(self._runtime_properties) if self._runtime_properties is not None else {
                'requested_threads': self.cpu_threads, 'effective_threads': None,
                'core_type': None, 'num_streams': None, 'precision': None,
            },
            "stages_ms": copy.deepcopy(self._latest_stats.get('stages_ms', {})),
            "source_frames_decoded": self._latest_stats.get('source_frames_decoded', 0),
            "frames_replaced": self._latest_stats.get('frames_replaced', 0),
            "decode_age_ms": self._latest_stats.get('decode_age_ms'),
            "frame_age_ms": age_ms,
            "next_retry_at": self._iso(self._next_retry_at),
            'study_classification':{**copy.deepcopy(self._study_status),'handoff':self._study_handoff.snapshot(),
                                    'persistence_context_queued':self._study_context_queued},
        }

    @staticmethod
    def _iso(value: datetime | None) -> str | None:
        return value.isoformat().replace("+00:00", "Z") if value is not None else None

    def _watchdog_loop(self) -> None:
        while True:
            self._wake.clear()
            with self._lock:
                if self._shutdown:
                    return
                self._retry_close_locked()
                desired = self._desired_running
                fatal_error = self._fatal_error
                process = self._process
                retry_at = self._next_retry_monotonic
                started_at = self._process_started_monotonic
                ready = self._worker_ready
                ready_at = self._worker_ready_monotonic
                frame_at = self._last_frame_monotonic
                healthy_since = self._healthy_since

            if not desired or fatal_error:
                self._wake.wait(self._poll_interval)
                continue

            now = self._clock()
            try:
                source_ready = bool(self.source_available())
            except Exception:
                source_ready = False
            if not source_ready:
                if process is not None:
                    self._recover(process, "Camera source is unavailable", count_restart=False)
                else:
                    with self._lock:
                        self._wait_for_source_locked()
                self._wake.wait(self._poll_interval)
                continue

            if process is not None:
                try:
                    exit_code = process.poll()
                except Exception:
                    exit_code = -1
                    reason = "Could not inspect inference worker process"
                else:
                    reason = f"Inference worker exited with code {exit_code}"
                if exit_code is not None:
                    self._recover(process, reason)
                    continue
                if not ready and started_at is not None and now - started_at >= self._startup_timeout:
                    self._recover(process, "Timed out waiting for inference worker readiness")
                    continue
                if ready and frame_at is None and ready_at is not None and now - ready_at >= self._stale_timeout:
                    self._recover(process, "No inference frames arrived after worker readiness")
                    continue
                if frame_at is not None and now - frame_at >= self._stale_timeout:
                    self._recover(process, "Inference frame progress became stale")
                    continue
                if healthy_since is not None and now - healthy_since >= self._healthy_reset:
                    with self._lock:
                        if self._process is process:
                            self._last_error = None
                            self._retry_delay = self._retry_initial
                            self._healthy_since = None
                self._wake.wait(self._poll_interval)
                continue

            if retry_at is not None and now < retry_at:
                self._wake.wait(min(self._poll_interval, retry_at - now))
                continue
            self._launch_if_requested()

    def _launch_if_requested(self) -> None:
        missing_asset = self._missing_asset()
        if missing_asset is not None:
            with self._lock:
                if self._desired_running and self._process is None:
                    self._fatal_error = True
                    self._state = "error"
                    self._last_error = f"{missing_asset} is missing"
                    self._next_retry_at = None
                    self._next_retry_monotonic = None
            return
        try:
            source_ready = bool(self.source_available())
        except Exception:
            source_ready = False
        if not source_ready:
            with self._lock:
                self._wait_for_source_locked()
            return

        with self._lock:
            if self._shutdown or not self._desired_running or self._fatal_error or self._process is not None:
                return
            self._retry_close_locked()
            if self._close_snapshot_locked()['capture_start_blocked']:
                self._state = 'waiting'
                return
            self._state = "starting" if self._restart_count == 0 else "recovering"
            self._next_retry_at = None
            self._next_retry_monotonic = None
            session_id = str(uuid4())
            self._session_id = session_id
            self._reset_process_metrics_locked()
            process = None
            job = None
            try:
                self.log_dir.mkdir(parents=True, exist_ok=True)
                evidence = None
                if self.review_evidence and self._live.enabled:
                    evidence = ROOT / 'output/vision/live-review' / session_id / 'uvh-review.ndjson'
                    evidence.parent.mkdir(parents=True, exist_ok=False)
                process = self._process_factory(
                    self._worker_args(session_id),
                    env=worker_environment(evidence),
                    shell=False,
                    stdin=subprocess.PIPE if self._live.enabled else subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    bufsize=64 * 1024,
                    creationflags=(getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0),
                    cwd=str(self.worker_path.parent.parent),
                )
                job = self._create_job(process)
            except Exception as exc:
                self._terminate_owned_process(process)
                self._close_job(job)
                self._schedule_retry_locked(
                    f"Could not start inference worker ({type(exc).__name__})", count_restart=True
                )
                self._session_id = None
                return

            self._process = process
            if self._live.enabled:
                self._live.begin(session_id)
            else:
                self._live.picture = PictureQuality()
            self._job = job
            self._last_error = None
            self._worker_ready = False
            self._worker_ready_monotonic = None
            self._process_started_monotonic = self._clock()
            self._last_frame_id = -1
            self._healthy_since = None
            self._state = "starting"
            self._stdout_thread = threading.Thread(
                target=self._read_messages,
                args=(process, session_id),
                name="traffic-analysis-stdout",
                daemon=True,
            )
            self._stderr_thread = threading.Thread(
                target=self._write_stderr_log,
                args=(process,),
                name="traffic-analysis-stderr",
                daemon=True,
            )
            self._stdout_thread.start()
            self._stderr_thread.start()

    def _worker_args(self, session_id: str) -> list[str]:
        args = [
            str(self.worker_path),
            "--source",
            self.source_url,
            "--weights",
            str(self.weights_path),
            "--session-id",
            session_id,
            "--max-fps",
            str(self.max_fps),
            "--cpu-threads",
            str(self.cpu_threads),
            '--cpu-core-type', self.cpu_core_type,
            "--opencv-threads",
            str(self.opencv_threads),
            "--engine",
            self.requested_engine,
            "--device",
            self.requested_device,
            '--tracker', self.tracker,
            '--detection-profile', self.detection_profile,
            '--input-size',str(self.input_size),
        ]
        if self.input_height is not None:
            args.extend(['--input-height', str(self.input_height)])
        if self.allow_cpu_fallback:
            args.append("--allow-cpu-fallback")
        if self.pipelined_output:
            args.append("--pipelined-output")
        if self._live.divider is not None:
            if self._live.camera_id != self._live.divider_camera_id:
                raise ValueError('Camera does not match the configured divider')
            args.extend(['--live-divider', *map(str, self._live.divider)])
        if self._live.continuity:
            args.append('--live-continuity')
        if self.preview_hz:
            args.extend(['--live-preview-hz', str(self.preview_hz)])
        if self._live.enabled:
            args.extend(['--live-uvh-hz',str(self._live.hz),'--stop-on-stdin'])
        if self.inference_requests == 3:
            args.extend(['--inference-requests', '3'])
        if self._speed_calibration is not None:
            if self.requested_device != 'cpu' or self.tracker != 'motion' or not self._speed_camera_id:
                raise ValueError('Speed requires CPU motion tracking and a registered camera')
            args.extend(['--speed-calibration',str(self._speed_calibration),'--speed-camera-id',self._speed_camera_id])
        if self._study_active:
            args.extend(['--study-classification','--study-bundle',str(self._study_bundle),'--study-camera-id',self._study_camera_id])
        from traffic_api.python_runtime import python_command

        return python_command(self.python_path, args)

    def _missing_asset(self) -> str | None:
        if not self.python_path.is_file():
            return "Inference Python interpreter"
        if not self.worker_path.is_file():
            return "Inference worker script"
        if not self.weights_path.is_file():
            return "Model weights"
        return None

    def _read_messages(self, process: Any, session_id: str) -> None:
        stream = getattr(process, "stdout", None)
        if stream is None:
            return
        while True:
            try:
                raw = stream.readline(_MAX_MESSAGE_BYTES + 1)
            except Exception:
                return
            if not raw:
                return
            if isinstance(raw, str):
                raw = raw.encode("utf-8", errors="replace")
            if len(raw) > _MAX_MESSAGE_BYTES:
                while raw and not raw.endswith(b"\n"):
                    try:
                        raw = stream.readline(_MAX_MESSAGE_BYTES + 1)
                    except Exception:
                        return
                    if isinstance(raw, str):
                        raw = raw.encode("utf-8", errors="replace")
                continue
            try:
                message = json.loads(raw)
            except (ValueError, RecursionError):
                continue
            if not isinstance(message, dict):
                continue
            kind = message.get("type")
            if kind == "ready":
                self._record_ready(process, session_id, message)
            elif kind == "frame":
                frame = self._validate_frame(message, session_id)
                if frame is not None:
                    if self._live.enabled:
                        # The generic validator also serves historical recordings with
                        # predicted boxes. Only observed boxes may receive a live vote.
                        for obj, raw_obj in zip(frame['objects'], message['objects']):
                            if raw_obj.get('observed') is not True:
                                obj['observed'] = False
                    self._record_frame(process, session_id, frame)
            elif kind == 'live_uvh' and len(raw)<=32*1024:
                with self._lock:
                    if self._live.enabled and ((process is self._process and self._worker_ready
                            and self._desired_running and self._session_id==session_id)
                            or self._study_draining==(process,session_id)):
                        self._live.packet(message)
            elif kind == 'assessment':
                if len(raw)<=32*1024:
                    with self._lock:
                        current=((process is self._process and session_id==self._session_id and self._desired_running and self._worker_ready)
                                 or self._study_draining==(process,session_id))
                        if self._study_handoff.persistence_mode:current=current and self._study_context_queued
                    if current:self._study_handoff.accept(message)
            elif kind == 'status':
                self._record_study_status(process,session_id,message)

    def _record_study_status(self,process,session_id,message):
        value=message.get('study_classification')
        try:
            from study_classification.contracts import validate_study_status
            value=validate_study_status(value)
        except (ValueError,TypeError,KeyError,RecursionError,OverflowError):return
        with self._lock:
            if process is self._process and session_id==self._session_id and message.get('session_id')==session_id and self._desired_running:
                if callable(self._study_context_consumer) and not self._study_context_queued:
                    value.update(state='blocked',ready=False,reason='persistence_context_unavailable')
                self._study_status=copy.deepcopy(value)

    def _record_ready(self, process: Any, session_id: str, message: dict[str, Any]) -> None:
        runtime = self._validate_runtime(message, session_id)
        if runtime is None:
            return
        with self._lock:
            if process is not self._process or session_id != self._session_id or not self._desired_running:
                return
            self._runtime_backend = runtime["runtime_backend"]
            self._execution_provider = runtime["execution_provider"]
            self._device = runtime["device"]
            self._fallback_reason = runtime["fallback_reason"]
            self._runtime_properties = runtime.get('runtime_properties')
            if self._live.enabled and self._live.bind_profile(message.get('live_tracking_profile')) is False:
                self._last_error = 'Mismatched live tracking profile'
                return
            self._worker_ready = True
            self._worker_ready_monotonic = self._clock()
            self._state = "waiting"
            if self._study_active:
                try:
                    from study_classification.bundle import load_bundle
                    import hashlib
                    from study_classification.pipeline import TRACKER_CONFIG
                    from dataset_tools.validation import file_sha256
                    bundle=load_bundle(self._study_bundle,expected_detector_sha256=file_sha256(self.weights_path),
                        expected_tracker_sha256=hashlib.sha256((json.dumps(TRACKER_CONFIG,sort_keys=True,separators=(',',':'))+'\n').encode()).hexdigest())
                    if callable(self._study_context_consumer):
                        from study_classification.contracts import validate_study_status
                        status=validate_study_status(message.get('study_classification'))
                        if not (status['ready'] and status.get('release_ready') and status.get('bundle_id')==bundle.bundle_id):
                            raise ValueError('Worker did not confirm approved bundle readiness')
                        self._study_context_queued=bool(self._study_context_consumer(
                            camera_id=self._study_camera_id,session_id=session_id,bundle_id=bundle.bundle_id,
                            classifier_model_version=bundle.manifest['classifier_model_version'],
                            taxonomy_version=bundle.manifest['taxonomy_version'],provenance=bundle.provenance))
                        if not self._study_context_queued:
                            raise ValueError('Persistence context queue unavailable')
                    self._study_handoff.reset(session_id,bundle.bundle_id,provenance=bundle.provenance,
                        model_version=bundle.manifest['classifier_model_version'],taxonomy_version=bundle.manifest['taxonomy_version'])
                except Exception:
                    self._study_context_queued=False
                    self._study_status.update(state='error',ready=False,reason='invalid_local_bundle')
        if self._study_active:self._record_study_status(process,session_id,message)

    def _validate_runtime(self, message: dict[str, Any], session_id: str) -> dict[str, Any] | None:
        """Accept only bounded, truthful provider details for the active worker."""
        if message.get("session_id") != session_id:
            return None
        profile = message.get('live_tracking_profile')
        if (profile is not None and not isinstance(profile, dict)
                or (profile or {}).get('input_height') != self.input_height):
            return None
        backend = message.get("runtime_backend")
        provider = message.get("execution_provider")
        device = message.get("device")
        requested = message.get("requested_device")
        reason = message.get("fallback_reason")
        if requested != self.requested_device:
            return None
        if backend == "openvino":
            if (
                self.requested_engine != "openvino"
                or requested != "cpu"
                or provider != "OpenVINOCPU"
                or device != "cpu"
                or reason is not None
            ):
                return None
        elif backend == "pytorch":
            if self.requested_engine != "onnxruntime":
                return None
            if provider != "PyTorchCPU" or device != "cpu" or requested != "cpu" or reason is not None:
                return None
        elif backend == "onnxruntime" and self.requested_engine == "onnxruntime" and provider == "CPUExecutionProvider" and device == "cpu":
            if requested == "cuda":
                if not self.allow_cpu_fallback or not isinstance(reason, str) or not reason.strip():
                    return None
            elif reason is not None:
                return None
        elif backend == "onnxruntime" and self.requested_engine == "onnxruntime" and provider == "CUDAExecutionProvider" and device == "cuda:0":
            if requested != "cuda" or reason is not None:
                return None
        else:
            return None
        if reason is not None and (not isinstance(reason, str) or not reason.strip() or len(reason) > 240):
            return None
        properties = message.get('runtime_properties')
        if properties is not None:
            required_properties = {'requested_threads', 'effective_threads', 'core_type', 'num_streams', 'precision'}
            if (not isinstance(properties, dict) or not required_properties <= set(properties)
                    or set(properties) - required_properties - {'inference_requests'}):
                return None
            if 'inference_requests' in properties:
                requests = properties['inference_requests']
                if not self._is_int(requests) or requests != self.inference_requests:
                    return None
            if properties['requested_threads'] != self.cpu_threads or not self._is_int(properties['requested_threads']):
                return None
            for key in ('effective_threads', 'num_streams'):
                value = properties[key]
                if value is not None and (not self._is_int(value) or not 1 <= value <= 1024):
                    return None
            if properties['core_type'] is not None and (not isinstance(properties['core_type'], str) or
                    properties['core_type'] not in {'ANY_CORE', 'PCORE_ONLY', 'ECORE_ONLY'}):
                return None
            if properties['precision'] is not None and properties['precision'] != 'FP32':
                return None
            properties = dict(properties)
        return {
            "runtime_backend": backend,
            "execution_provider": provider,
            "device": device,
            "fallback_reason": reason,
            'runtime_properties': properties,
        }

    def _validate_frame(self, message: dict[str, Any], session_id: str) -> dict[str, Any] | None:
        if message.get("session_id") != session_id:
            return None
        frame_id = message.get("frame_id")
        width = message.get("width")
        height = message.get("height")
        if not self._is_int(frame_id) or not 0 <= frame_id <= 2**63 - 1:
            return None
        if not self._is_int(width) or not self._is_int(height) or not (1 <= width <= 16384 and 1 <= height <= 16384):
            return None
        timestamp = message.get("timestamp")
        if not isinstance(timestamp, str) or len(timestamp) > 80:
            return None
        try:
            parsed_timestamp = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed_timestamp.tzinfo is None:
            return None
        inference_ms = self._finite_number(message.get("inference_ms"), minimum=0.0)
        inference_fps = self._finite_number(message.get("inference_fps"), minimum=0.0)
        if inference_ms is None or inference_fps is None:
            return None
        telemetry = self._validate_telemetry(message, frame_id)
        if telemetry is None:
            return None
        raw_objects = message.get("objects")
        if not isinstance(raw_objects, list) or len(raw_objects) > _MAX_OBJECTS:
            return None
        objects: list[dict[str, Any]] = []
        for item in raw_objects:
            validated = self._validate_object(item)
            if validated is None:
                return None
            objects.append(validated)

        tracking = None
        if 'tracking' in message:
            raw_tracking = message['tracking']
            if not isinstance(raw_tracking, dict) or raw_tracking.get('algorithm') not in ('motion_v1', 'motion_v2'):
                return None
            min_hits = raw_tracking.get('min_hits')
            retention = self._finite_number(raw_tracking.get('max_lost_seconds'), minimum=0.1, maximum=5.0)
            ended = raw_tracking.get('ended_ids')
            if not self._is_int(min_hits) or not 2 <= min_hits <= 10 or retention is None:
                return None
            if not isinstance(ended, list) or len(ended) > 512:
                return None
            def valid_identity(value):
                if not isinstance(value, str) or len(value) > 128:
                    return False
                prefix, separator, number = value.rpartition(':')
                return (separator and prefix == session_id and number.isascii() and number.isdecimal()
                        and 0 < int(number) <= 2**63 - 1)
            if len(set(v for v in ended if isinstance(v, str))) != len(ended) or not all(valid_identity(v) for v in ended):
                return None
            for obj in objects:
                if not valid_identity(obj['track_id']) or 'confirmed' not in obj:
                    return None
                if obj['first_frame_id'] > frame_id or obj['track_hits'] > frame_id - obj['first_frame_id'] + 1:
                    return None
                if datetime.fromisoformat(obj['first_seen_at'].replace('Z','+00:00')) > parsed_timestamp:
                    return None
                if obj['confirmed'] != (obj['track_hits'] >= min_hits) or obj['track_id'] in ended:
                    return None
            tracking = {'algorithm':raw_tracking['algorithm'],'min_hits':min_hits,'max_lost_seconds':retention,'ended_ids':ended}

        encoded_jpeg = message.get("image_jpeg_base64")
        if 'preview_omitted' in message:
            if not self.preview_hz or message['preview_omitted'] is not True or 'image_jpeg_base64' in message:
                return None
        else:
            max_encoded_length = ((_MAX_JPEG_BYTES + 2) // 3) * 4
            if not isinstance(encoded_jpeg, str) or len(encoded_jpeg) > max_encoded_length:
                return None
            try:
                jpeg = base64.b64decode(encoded_jpeg, validate=True)
            except (ValueError, binascii.Error):
                return None
            if len(jpeg) > _MAX_JPEG_BYTES or not jpeg.startswith(b"\xff\xd8") or not jpeg.endswith(b"\xff\xd9"):
                return None

        result = {
            "frame_id": frame_id,
            "session_id": session_id,
            "timestamp": timestamp,
            "width": width,
            "height": height,
            "inference_ms": inference_ms,
            "inference_fps": inference_fps,
            "objects": objects,
            **({"image_jpeg_base64": encoded_jpeg} if encoded_jpeg else {"preview_omitted": True}),
            **telemetry,
        }
        if tracking is not None:
            result['tracking'] = tracking
        try:
            # Keep the optional speed and persistence dependencies off the
            # stdout reader's first-frame path for ordinary camera previews.
            if message.get('source_time') is not None:
                from traffic_api.live_speed import validate_source_time

                result['source_time'] = validate_source_time(message['source_time'])
            if 'speed' in message:
                from traffic_api.live_speed import validate_speed

                result['speed'] = validate_speed(message['speed'],session_id=session_id,frame_id=frame_id,
                    source_time=result.get('source_time'),camera_id=self._speed_camera_id)
        except (ValueError,TypeError,KeyError,OverflowError,ZeroDivisionError):
            return None
        return result

    def _validate_telemetry(self, message: dict[str, Any], frame_id: int) -> dict[str, Any] | None:
        """Bound optional diagnostics independently of persisted track metadata."""
        result: dict[str, Any] = {}
        if 'picture_signal' in message:
            signal = message['picture_signal']
            if not isinstance(signal, str) or signal not in PICTURE_SIGNALS:
                return None
            result['picture_signal'] = signal
        if 'stages_ms' in message:
            stages = message['stages_ms']
            allowed = {'preprocess', 'forward', 'postprocess', 'tracking', 'annotate',
                       'jpeg', 'output_queue_wait', 'decode_conversion', 'speed'}
            if not isinstance(stages, dict) or not set(stages).issubset(allowed):
                return None
            values = {key: self._finite_number(value, minimum=0.0, maximum=60000.0)
                      for key, value in stages.items()}
            if any(value is None for value in values.values()):
                return None
            result['stages_ms'] = values
        for key in ('source_frames_decoded', 'frames_replaced'):
            if key in message:
                value = message[key]
                if not self._is_int(value) or not 0 <= value <= 2**63 - 1:
                    return None
                result[key] = value
        if 'source_frames_decoded' in result:
            if result['source_frames_decoded'] < frame_id or result.get('frames_replaced', 0) > result['source_frames_decoded']:
                return None
        elif 'frames_replaced' in result:
            return None
        if 'decode_age_ms' in message:
            value = message['decode_age_ms']
            age = self._finite_number(value, minimum=0.0, maximum=600000.0) if value is not None else None
            if value is not None and age is None:
                return None
            result['decode_age_ms'] = age
        return result

    def _validate_object(self, item: Any) -> dict[str, Any] | None:
        if not isinstance(item, dict):
            return None
        track_id = item.get("track_id")
        if not (isinstance(track_id, (str, int)) and not isinstance(track_id, bool)):
            return None
        label = item.get("label")
        if not isinstance(label, str) or not label.strip() or len(label) > 120:
            return None
        confidence = self._finite_number(item.get("confidence"), minimum=0.0, maximum=1.0)
        box = item.get("box")
        if confidence is None or not isinstance(box, list) or len(box) != 4:
            return None
        coordinates = [self._finite_number(value, minimum=0.0, maximum=1.0) for value in box]
        if any(value is None for value in coordinates):
            return None
        x1, y1, x2, y2 = coordinates
        if x1 > x2 or y1 > y2:
            return None
        result = {
            "track_id": track_id,
            "label": label,
            "confidence": confidence,
            "box": [x1, y1, x2, y2],
        }
        extra = ('confirmed', 'track_hits', 'first_frame_id', 'first_seen_at')
        if any(key in item for key in extra):
            if not all(key in item for key in extra) or not isinstance(item['confirmed'], bool):
                return None
            if not self._is_int(item['track_hits']) or not 1 <= item['track_hits'] <= 2**63 - 1:
                return None
            if not self._is_int(item['first_frame_id']) or not 0 <= item['first_frame_id'] <= 2**63 - 1:
                return None
            if not isinstance(item['first_seen_at'], str) or len(item['first_seen_at']) > 80:
                return None
            try:
                first_seen = datetime.fromisoformat(item['first_seen_at'].replace('Z','+00:00'))
                if first_seen.tzinfo is None:
                    return None
            except ValueError:
                return None
            result.update({key:item[key] for key in extra})
        return result

    def _record_frame(self, process: Any, session_id: str, frame: dict[str, Any]) -> None:
        now = self._clock()
        with self._lock:
            if (
                process is not self._process
                or session_id != self._session_id
                or not self._worker_ready
                or not self._desired_running
                or frame["frame_id"] <= self._last_frame_id
            ):
                # Complete in-flight vote verification without admitting frames
                # to the passage writer after its end-of-session fence.
                if self._live.enabled and self._study_draining == (process, session_id):
                    self._live.frame(frame, admitted=False)
                return
            self._last_frame_id = frame["frame_id"]
            self._last_frame_at = datetime.now(timezone.utc)
            # Receipt time belongs to this supervisor, never to worker input.
            frame['received_at'] = self._iso(self._last_frame_at)
            self._last_frame_monotonic = now
            self._latest_stats = {k: frame[k] for k in (
                'stages_ms','source_frames_decoded','frames_replaced','decode_age_ms') if k in frame}
            if not frame.get('preview_omitted'):
                self._last_frame = frame
                self._preview_at = now
            self._inference_ms = frame["inference_ms"]
            self._inference_fps = frame["inference_fps"]
            self._frames_processed += 1
            if self._live.enabled:
                self._live.frame(frame)
            else:
                self._live.picture.observe(frame)
            if self._healthy_since is None:
                self._healthy_since = now
            self._state = "running"
            if self._frame_consumer is not None:
                metadata = {key:frame[key] for key in ('session_id','frame_id','timestamp')}
                metadata['objects'] = copy.deepcopy(frame['objects'])
                if 'tracking' in frame:
                    metadata['tracking'] = copy.deepcopy(frame['tracking'])
                for key in ('source_time','speed'):
                    if key in frame:metadata[key] = copy.deepcopy(frame[key])
                try:
                    if self._frame_consumer(metadata) is False and self._live.enabled:
                        self._live.frame_errors += 1
                except Exception as error:
                    if self._live.enabled:
                        self._live.frame_errors += 1
                    logging.getLogger(__name__).warning('Track metadata listener failed (%s)', type(error).__name__)

    def _notify_session_end_locked(self, session_id: str | None, reason: str,*,reset_handoff=True) -> None:
        if reset_handoff:
            self._study_handoff.reset()
            self._study_context_queued=False
        self._study_status['ready']=False
        if self._study_active:self._study_status.update(state='stopped',reason='stopped')
        if session_id is not None and self._session_consumer is not None:
            self._unaccepted_close = (session_id, reason)
            self._retry_close_locked()

    def _retry_close_locked(self) -> None:
        if self._unaccepted_close is not None and self._session_consumer is not None:
            try:
                accepted = self._session_consumer(*self._unaccepted_close)
                if accepted is True or (accepted is None and self._session_close_status is None):
                    # Preserve legacy notification-only listeners. A production
                    # adapter with durability status must give a Boolean receipt.
                    self._unaccepted_close = None
            except Exception as error:
                logging.getLogger(__name__).warning('Track session listener failed (%s)', type(error).__name__)

    def _close_snapshot_locked(self) -> dict[str, Any]:
        state = {'session_id': None, 'state': 'none', 'error': None}
        if self._session_close_status is not None:
            try:
                state = self._session_close_status().get('session_close', state)
            except Exception:
                state = {**state, 'state': 'error', 'error': 'Session close status unavailable'}
        if self._unaccepted_close is not None:
            state = {'session_id': self._unaccepted_close[0], 'state': 'error',
                     'error': 'Session close ownership not accepted'}
        return {'session_close': dict(state), 'capture_start_blocked': state['state'] in {'pending', 'error'}}

    def _require_capture_admission_locked(self) -> None:
        self._retry_close_locked()
        if self._close_snapshot_locked()['capture_start_blocked']:
            raise CaptureStartBlocked('Previous analysis session is still being journaled')

    @staticmethod
    def _is_int(value: Any) -> bool:
        return isinstance(value, int) and not isinstance(value, bool)

    @staticmethod
    def _finite_number(value: Any, *, minimum: float, maximum: float = math.inf) -> float | None:
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return None
        try:
            result = float(value)
        except (OverflowError, ValueError):
            return None
        if not math.isfinite(result) or result < minimum or result > maximum:
            return None
        return result

    def _write_stderr_log(self, process: Any) -> None:
        stream = getattr(process, "stderr", None)
        if stream is None:
            return
        logger = logging.getLogger(f"traffic_api.analysis.{id(process)}")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        handler: RotatingFileHandler | None = None
        try:
            # Launch already prepared the directory. A silent worker can exit
            # before a slow file open returns, leaving a Windows handle in use.
            handler = RotatingFileHandler(
                self.log_dir / "analysis.log",
                maxBytes=1_048_576,
                backupCount=2,
                encoding="utf-8",
                delay=True,
            )
            logger.addHandler(handler)
            while True:
                line = stream.readline(65536)
                if not line:
                    break
                if isinstance(line, bytes):
                    line = line.decode("utf-8", errors="replace")
                logger.info("%s", line.rstrip())
        except (OSError, ValueError):
            return
        finally:
            if handler is not None:
                logger.removeHandler(handler)
                handler.close()

    def _recover(self, process: Any, reason: str, *, count_restart: bool = True) -> None:
        with self._action_lock:
            with self._lock:
                if process is not self._process:
                    return
                self._process = None
                job = self._job
                self._job = None
                readers = (self._stdout_thread, self._stderr_thread)
                self._study_draining=(process,self._session_id)
                self._notify_session_end_locked(self._session_id, 'source_lost' if not count_restart else 'worker_failed',reset_handoff=False)
                self._session_id = None
                self._worker_ready = False
                self._worker_ready_monotonic = None
                self._process_started_monotonic = None
                self._reset_process_metrics_locked()
                if self._desired_running:
                    if reason == "Camera source is unavailable":
                        self._wait_for_source_locked()
                    else:
                        self._schedule_retry_locked(reason, count_restart=count_restart)
                else:
                    self._state = "stopped"
            self._terminate_owned_process(process)
            self._close_job(job)
            self._join_readers(readers)
            self._study_handoff.drain(timeout=.5)
            with self._lock:
                if self._live.session:
                    self._live.error = self._live.error or 'interrupted'
                self._live.finish()
                self._study_draining=None
                self._study_handoff.reset()
                self._study_context_queued=False

    def _wait_for_source_locked(self) -> None:
        if not self._desired_running:
            return
        self._state = "waiting"
        preserve_crash_backoff = (
            self._next_retry_monotonic is not None
            and self._last_error not in (None, "Camera source is unavailable")
        )
        if not preserve_crash_backoff:
            self._last_error = None
            self._next_retry_at = None
            self._next_retry_monotonic = None
            self._retry_delay = self._retry_initial

    def _schedule_retry_locked(self, reason: str, *, count_restart: bool) -> None:
        if not self._desired_running:
            self._state = "stopped"
            self._next_retry_at = None
            self._next_retry_monotonic = None
            return
        if count_restart:
            self._restart_count += 1
        delay = self._retry_delay
        self._retry_delay = min(self._retry_max, self._retry_delay * 2)
        self._last_error = reason
        self._state = "recovering"
        self._next_retry_monotonic = self._clock() + delay
        self._next_retry_at = datetime.now(timezone.utc) + timedelta(seconds=delay)

    def _reset_process_metrics_locked(self) -> None:
        self._worker_ready = False
        self._worker_ready_monotonic = None
        self._process_started_monotonic = None
        self._last_frame_id = -1
        self._last_frame_at = None
        self._last_frame_monotonic = None
        self._last_frame = None
        self._preview_at = None
        self._latest_stats = {}
        self._inference_ms = None
        self._inference_fps = None
        self._healthy_since = None
        self._runtime_backend = None
        self._execution_provider = None
        self._device = "unknown"
        self._fallback_reason = None
        self._runtime_properties = None

    def _create_job(self, process: Any) -> Any | None:
        if self._job_factory is not None:
            return self._job_factory(process)
        if os.name != "nt":
            return None
        from traffic_api.process_job import ProcessJob

        return ProcessJob(process)

    def _terminate_owned_process(self, process: Any | None) -> None:
        if process is None:
            return
        if self._live.enabled and getattr(process,'stdin',None) is not None:
            try:
                # EOF requests a bounded classifier drain. Keep the existing
                # Windows job termination path if a native call does not return.
                process.stdin.close()
                process.wait(timeout=self._terminate_timeout)
            except (OSError, subprocess.TimeoutExpired, TimeoutError):
                pass
        try:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=self._terminate_timeout)
                except (subprocess.TimeoutExpired, TimeoutError):
                    process.kill()
                    process.wait(timeout=self._terminate_timeout)
        except Exception:
            try:
                process.kill()
            except Exception:
                pass

    @staticmethod
    def _close_job(job: Any | None) -> None:
        if job is not None:
            try:
                job.close()
            except Exception:
                pass

    @staticmethod
    def _join_readers(readers: tuple[threading.Thread | None, threading.Thread | None]) -> None:
        for reader in readers:
            if reader is not None and reader is not threading.current_thread():
                reader.join(timeout=1.0)

