"""Optional isolated study sidecar; generic observations are read, never edited."""
from __future__ import annotations

from dataclasses import asdict
from collections import OrderedDict
from pathlib import Path

from dataset_tools.validation import file_sha256
from .bundle import OFFLINE_TRACKER_CONFIG, TRACKER_CONFIG, load_bundle, tracker_config_sha256
from .contracts import JobToken, ELIGIBLE_LABELS, canonical_uuid


class StudyPipeline:
    def __init__(self, *, enabled=False, manifest=None, camera_id=None, session_id=None,
                 detector_path=None, offline=False, allow_unapproved_shadow=False,
                 tracker_algorithm='motion_v1', adapter_factory=None):
        self.scheduler=None;self.bundle=None;self.crop_config=None
        self.camera_id=camera_id;self.session_id=session_id
        self._samples=OrderedDict()
        self._health={'enabled':bool(enabled),'state':'disabled','ready':False,'reason':'disabled_by_default',
                      'durable_handoff_ready':False,'observations_skipped':0,'quality_rejected':0}
        if not enabled:return
        try:
            canonical_uuid(camera_id);canonical_uuid(session_id)
            if allow_unapproved_shadow and not offline:
                raise ValueError('Unapproved models may run only in explicit offline shadow tests')
            offline_motion_v2 = offline and tracker_algorithm == OFFLINE_TRACKER_CONFIG['algorithm']
            tracker_config = OFFLINE_TRACKER_CONFIG if offline_motion_v2 else TRACKER_CONFIG
            if tracker_algorithm != tracker_config['algorithm']:
                raise ValueError('Unsupported tracker for this study pipeline')
            if manifest is None or detector_path is None:
                raise ValueError('A complete local classification bundle is required')
            self.bundle=load_bundle(Path(manifest),expected_detector_sha256=file_sha256(Path(detector_path)),
                expected_tracker_sha256=tracker_config_sha256(tracker_config),
                allow_shadow=allow_unapproved_shadow, allow_offline_motion_v2=offline_motion_v2)
            from .runtime import CpuClassifier
            from .crops import CropConfig
            from .aggregation import AggregationPolicy,TrackAggregator
            from .scheduler import Scheduler
            adapter=(adapter_factory or CpuClassifier)(self.bundle)
            self.crop_config=adapter.crop_config
            policy=self.bundle.manifest['policy']
            aggregation=TrackAggregator(AggregationPolicy(**{key:policy[key] for key in (
                'min_views','min_separation_seconds','deadline_seconds','max_evidence','max_tracks',
                'retention_seconds','min_confidence')},allow_classification=self.bundle.release_ready),
                provenance=self.bundle.provenance)
            self.scheduler=Scheduler(adapter,aggregation,active_session_id=session_id,
                active_bundle_id=self.bundle.bundle_id,workspace_bytes=self.crop_config.workspace_bytes,
                expected_model_version=self.bundle.manifest['classifier_model_version'],
                expected_taxonomy_version=self.bundle.manifest['taxonomy_version'],
                expected_preprocessing_sha256=self.bundle.provenance['preprocessing_sha256'],
                max_outstanding=policy['max_outstanding'],max_owned_bytes=policy['max_owned_bytes'])
            self._health.update(state='shadow' if not self.bundle.release_ready else 'ready',ready=True,
                reason='unapproved_offline_shadow' if not self.bundle.release_ready else 'bundle_verified',
                bundle_id=self.bundle.bundle_id,release_ready=self.bundle.release_ready)
        except Exception as error:
            self._health.update(state='error',ready=False,reason='bundle_or_runtime_unavailable',error_type=type(error).__name__)

    def submit_frame(self,bgr,metadata):
        if self.scheduler is None:return
        from .crops import owned_crop_bgr
        height,width=bgr.shape[:2]
        try:
            for obj in metadata['objects']:
                if obj.get('confirmed') is not True:continue
                prefix,separator,number=obj['track_id'].rpartition(':')
                if prefix!=self.session_id or not separator or not number.isascii() or not number.isdecimal():continue
                token=JobToken(camera_id=self.camera_id,session_id=self.session_id,source_track_id=int(number),
                    source_frame_id=metadata['frame_id'],source_occurred_at=metadata['timestamp'],
                    bundle_id=self.bundle.bundle_id,classifier_model_version=self.bundle.manifest['classifier_model_version'],
                    taxonomy_version=self.bundle.manifest['taxonomy_version'],preprocessing_sha256=self.bundle.provenance['preprocessing_sha256'],
                    observed_label=obj['label'])
                if obj['label'] not in ELIGIBLE_LABELS:
                    # No image or classifier job is needed for person/bicycle.
                    self.scheduler.observe_not_applicable(token)
                    continue
                # Coverage includes every confirmed eligible track, including
                # ones whose crops are all rejected or whose job queue is full.
                # Observing metadata does not count as accepted image evidence.
                if not self.scheduler.observe(token):
                    self._health['observations_skipped']+=1;continue
                from .contracts import utc_time
                instant=utc_time(token.source_occurred_at).timestamp()
                sampled=self._samples.get(token.track_key)
                if sampled and (sampled[1]>=5 or instant-sampled[0]<self.bundle.manifest['policy']['min_separation_seconds']):
                    self._health['observations_skipped']+=1;continue
                budget=self.scheduler.available_crop_bytes(token)
                if budget<=0:
                    self._health['observations_skipped']+=1;continue
                box=[value*extent for value,extent in zip(obj['box'],(width,height,width,height))]
                crop,quality=owned_crop_bgr(bgr,box,self.crop_config,max_bytes=budget)
                if crop is None:
                    self._health['quality_rejected']+=1;continue
                if not self.scheduler.submit(token,crop,quality_score=quality.score):
                    self._health['observations_skipped']+=1
                else:
                    self._samples[token.track_key]=(instant,(sampled[1]+1) if sampled else 1)
                    self._samples.move_to_end(token.track_key)
                    while len(self._samples)>512:self._samples.popitem(last=False)
                del crop
        except Exception as error:
            self._health.update(state='degraded',reason='classifier_submission_error',error_type=type(error).__name__)

    def poll_results(self):
        return self.scheduler.poll_results() if self.scheduler else []

    def snapshot(self):
        return {**self._health,'scheduler':self.scheduler.snapshot() if self.scheduler else None}

    def close(self):
        if self.scheduler:self.scheduler.stop(timeout=.5)
        self._health['ready']=False
        if self._health['enabled']:
            self._health.update(state='stopped',reason='stopped')
