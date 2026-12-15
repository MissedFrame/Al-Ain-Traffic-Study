"""Bind validated live frames to a registered camera and a pinned model."""
import hashlib
import json
from pathlib import Path
import threading
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError

from traffic_api.models import Camera, ModelVersion


class CaptureRegistrationError(RuntimeError):
    def __init__(self, detail: str, status_code: int = 409, code: str | None = None):
        super().__init__(detail)
        self.status_code = status_code
        self.code = code


class TrackPersistence:
    def __init__(self, settings, session_factory, writer=None):
        self.settings = settings
        self.sessions = session_factory
        if writer is None:
            from traffic_api.persistence import TrackWriter
            writer = TrackWriter(settings.database_url, settings.track_outbox_path, session_factory=session_factory,
                                 outbox_max_bytes=settings.track_outbox_max_bytes)
        self.writer = writer
        self._camera_id = None
        self._lock = threading.Lock()
        self._error = None

    def open(self):
        try:
            self.writer.open()
        except Exception:
            self._error = 'Local track outbox could not be opened'

    def prepare_capture(self):
        """DB/model setup happens once at explicit Start, never in inference."""
        if self.writer.snapshot().get('capture_start_blocked'):
            raise CaptureRegistrationError('Previous analysis session is still being journaled',
                                           code='prior_session_close_pending')
        if self.settings.analysis_device != 'cpu':
            raise CaptureRegistrationError('This project is configured for CPU-only capture')
        from traffic_api.live_profile import host_profile
        live = host_profile(self.settings)
        weights = Path(live.weights)
        if not weights.is_file():
            raise CaptureRegistrationError('Prepare the local model before starting capture')
        try:
            self.writer.open()  # Retry local-outbox setup if startup could not open it.
            digest = hashlib.sha256(weights.read_bytes()).hexdigest()
            profile = self.settings.analysis_detection_profile
            detection_settings = {'profile':'standard','max_output_objects':300,'passes':1}
            model_settings = {
                'input_size':self.settings.analysis_input_size, 'precision':'FP32', 'confidence':0.25, 'nms_iou':0.45,
                'classes':['person','bicycle','car','motorcycle','bus','truck'],
                'classification':'generic COCO labels; LV/MV/HV not inferred',
                'detector':'OTVision YoloDetector',
                'detection_profile':profile,
                'detection_settings':detection_settings,
                'max_output_objects':300,
                'tracker': 'motion_v2' if self.settings.analysis_tracker == 'motion' else 'OTVision IouTracker',
                'tracker_settings': ({'algorithm':'motion_v2','max_lost_seconds':1.5,'min_hits':3,'min_confidence':0.27,
                                      'tentative_lost_seconds':0.3,'assignment':'bounded-confidence class-gated global motion',
                                      'recent_overlap_seconds':0.12,'recent_overlap_iou':0.38,
                                      'recent_predicted_overlap':True,'high_confidence':0.6,
                                      'high_confidence_cost_discount':0.2,
                                      'duplicate_birth_policy':'exact_same_class_box',
                                      'stale_track_gate_after_seconds':0.25,'max_tracks':512,
                                      'classes':sorted(['person','bicycle','car','motorcycle','bus','truck'])}
                                     if self.settings.analysis_tracker == 'motion' else {'missed_frames':10}),
                'engine':self.settings.analysis_engine,
                'runtime_requested':{'cpu_threads':live.threads,
                                     'cpu_core_type':live.core_type,
                                     'opencv_threads':self.settings.analysis_opencv_threads},
                'device':'cpu',
            }
            if live.input_height is not None:
                model_settings['input_height'] = live.input_height
            if getattr(self.settings, 'analysis_inference_requests', 1) == 3:
                model_settings['runtime_requested']['inference_requests'] = 3
            config_digest = hashlib.sha256(json.dumps(model_settings, sort_keys=True).encode()).hexdigest()[:8]
            version = f'{weights.stem[:30]}-{digest[:12]}-{self.settings.analysis_input_size}-fp32-{config_digest}'
            return self._bind_capture(None, weights, digest, version, model_settings)
        except CaptureRegistrationError:
            raise
        except (SQLAlchemyError, OSError):
            self._error = 'Database or local track storage is unavailable'
            raise CaptureRegistrationError(self._error, 503) from None
        except Exception:
            self._error = 'Track storage could not prepare this capture'
            raise CaptureRegistrationError(self._error, 503) from None

    def prepare_browser_capture(self, camera_id: UUID, *, weights_path, model_sha256, model_profile):
        """Bind the enabled guest viewpoint and verified per-worker model profile."""
        if self.writer.snapshot().get('capture_start_blocked'):
            raise CaptureRegistrationError('Previous analysis session is still being journaled',
                                           code='prior_session_close_pending')
        weights = Path(weights_path)
        config_digest = hashlib.sha256(json.dumps(model_profile, sort_keys=True).encode()).hexdigest()[:8]
        version = f'{weights.stem[:30]}-{model_sha256[:12]}-640-fp32-browser-{config_digest}'
        try:
            self.writer.open()
            return self._bind_capture(camera_id, weights, model_sha256, version, model_profile)
        except CaptureRegistrationError:
            raise
        except (SQLAlchemyError, OSError, RuntimeError):
            self._error = 'Database or local track storage is unavailable'
            raise CaptureRegistrationError(self._error, 503) from None

    def _bind_capture(self, camera_id, weights, digest, version, model_settings):
        with self.sessions() as db:
            if camera_id is None:
                camera = db.scalar(select(Camera).where(Camera.is_active.is_(True)))
                if camera is None:
                    raise CaptureRegistrationError('Register and activate a camera before starting saved tracking')
                if not camera.is_enabled or camera.media_path != self.settings.camera_stream_path:
                    raise CaptureRegistrationError('The active camera does not match this USB capture source')
            else:
                camera = db.scalar(select(Camera).where(Camera.id == camera_id, Camera.is_enabled.is_(True)))
                if camera is None or not camera.is_enabled:
                    raise CaptureRegistrationError('The registered viewpoint is unavailable')
            camera_id = camera.id
            from traffic_api.passage_store import capture_context
            from traffic_api.turning_store import capture_context as turning_capture_context
            counting_context = capture_context(db, camera_id)
            turning_context = turning_capture_context(db, camera_id)
            if (counting_context['lines'] or turning_context is not None) and model_settings['tracker'] != 'motion_v2':
                if counting_context['lines']:
                    raise CaptureRegistrationError('Configured passage counting requires the motion tracker')
                raise CaptureRegistrationError('Configured turning counting requires the motion tracker')
            db.execute(insert(ModelVersion).values(
                id=uuid4(), version=version, weights_ref=str(weights),
                weights_sha256=digest, license_id='AGPL-3.0', settings=model_settings,
            ).on_conflict_do_nothing(index_elements=['version']))
            model_id = db.scalar(select(ModelVersion.id).where(ModelVersion.version == version))
            db.commit()
        self.writer.prepare_capture(camera_id, model_id, counting_context=counting_context,
                                    turning_context=turning_context)
        with self._lock:
            self._camera_id = camera_id
            self._error = None
        return camera_id

    def submit_frame(self, frame):
        with self._lock:
            camera_id = self._camera_id
        if camera_id is None:
            self._error = 'No registered camera is bound to this analysis session'
            return False
        try:
            accepted = self.writer.submit_frame(camera_id, frame['session_id'], frame['frame_id'],
                                                frame['timestamp'], frame['objects'], tracking=frame.get('tracking'),
                                                **{key:frame[key] for key in ('source_time','speed') if key in frame})
            if accepted:
                self._error = None
            return accepted
        except Exception:
            self._error = 'Track observation could not be queued'
            return False

    def end_session(self, session_id, reason):
        try:
            return self.writer.end_session(session_id, reason)
        except Exception:
            self._error = 'Track session closure could not be queued'
            return False

    def register_assessment_context(self, **context):
        """Queue a verified bundle binding using the registry-pinned camera."""
        with self._lock:
            camera_id=self._camera_id
        if camera_id is None or str(camera_id)!=context.get('camera_id'):
            return False
        try:
            return self.writer.register_assessment_context(**context)
        except Exception:
            self._error='Assessment context could not be queued'
            return False

    def submit_assessment(self, assessment):
        # The writer checks the event's immutable historical context. Do not
        # compare with the mutable current camera after a Stop/new capture.
        try:
            return self.writer.submit_assessment(assessment)
        except Exception:
            self._error='Assessment metadata could not be queued'
            return False

    def snapshot(self):
        result = self.writer.snapshot()
        with self._lock:
            error = self._error
        if error:
            return {**result, 'status':'error', 'error':error}
        return result

    def close(self, timeout=5.0):
        return self.writer.close(timeout=timeout)
