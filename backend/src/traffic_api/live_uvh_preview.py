"""Bounded host-only live class estimates, separate from approved assessments.

Calls are serialized by the analysis supervisor. Only metadata is retained.
The publisher and classifier run independently, so an estimate can beat the
JPEG for the same frame. Wait for the supervisor to validate the frame first.
"""
from collections import OrderedDict, deque
import math
import hashlib
import json
import re

from study_classification.recording_uvh26 import UVH26_MODEL
from study_classification.recording_visual_classification import MOTOR_LABELS
from traffic_api.picture_quality import PictureQuality


_LABELS = {'LV','MV','HV','MC','UNKNOWN','PENDING'}
_STATES = {'warming','running','degraded','unavailable','stopped'}
_KEYS = {'track_id','epoch','frame_id','elapsed_us','revision','supporting_views','study_class','reason'}


def _valid(packet, session_id, policy, policy_id):
    if (packet.get('session_id') != session_id or packet.get('state') not in _STATES
            or packet.get('error') not in (None,'startup_failed','inference_failed','gpu_busy','runtime_missing')):
        return False
    rows, metrics = packet.get('updates'), packet.get('metrics')
    if (not isinstance(rows,list) or len(rows)>50 or not isinstance(metrics,dict) or len(metrics)>24
            or any(not re.fullmatch('[a-z_]{1,40}',k) or type(v) not in (int,float)
                   or not 0 <= v < 2**63 or not math.isfinite(v) for k,v in metrics.items())):
        return False
    if packet['state']=='unavailable':
        return not rows
    if (packet.get('model_sha256') != UVH26_MODEL['checkpoint_sha256']
            or packet.get('policy_id') != policy_id
            or packet.get('policy_sha256') != policy):
        return False
    for row in rows:
        if (not isinstance(row,dict) or set(row)!=_KEYS or row['study_class'] not in _LABELS
                or not re.fullmatch(re.escape(session_id)+r':[1-9][0-9]{0,18}',row['track_id'])
                or not re.fullmatch('[a-z_]{1,80}',row['reason'])
                or not isinstance(row['epoch'],str) or not 1<=len(row['epoch'])<=256
                or any(type(row[k]) is not int or not 0<=row[k]<2**63
                       for k in ('revision','frame_id','elapsed_us','supporting_views'))
                or not row['revision'] or not row['frame_id'] or row['supporting_views']>128
                or (row['study_class'] not in ('PENDING','UNKNOWN') and row['supporting_views']<3)):
            return False
    return True


class LivePreview:
    def __init__(self):
        self.enabled = False
        self.hz = 10
        self.store = None
        self.camera_id = None
        self.session = self.last = None
        self.rows = OrderedDict()
        self.frames = OrderedDict()
        self.waiting = deque(maxlen=8)
        self.revision = 0
        self.metrics = {}
        self.error = None
        self.epoch = None
        self.state = 'stopped'
        self.rejected = 0
        self.frame_errors = 0
        self.policy = self.policy_id = None
        self.divider = self.divider_camera_id = None
        self.continuity = False
        self.input_size = 640
        self.input_height = None
        self.preview_hz = None
        self._changed = {}
        self._floor = self._last_vote = 0
        self.picture = PictureQuality()

    def tracking(self):
        config = dict(version=1, continuity=self.continuity, divider=self.divider,
                      input_size=self.input_size, preview_hz=self.preview_hz)
        if self.input_height is not None:
            config['input_height'] = self.input_height
        digest = hashlib.sha256(json.dumps(config, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        return dict(config, sha256=digest)


    def begin(self, session_id, *, archived_v1=False, policy_id=None):
        """Pin one policy before accepting packets, including restored v1/v2 traces."""
        from vision.live_uvh import ARCHIVED_POLICY_ID, LEGACY_POLICY_ID, POLICY_ID, policy_sha256
        if archived_v1 and policy_id not in (None, ARCHIVED_POLICY_ID):
            raise ValueError('Conflicting live UVH-26 policies')
        if policy_id is None:
            policy_id = ARCHIVED_POLICY_ID if archived_v1 else POLICY_ID
        if policy_id not in (ARCHIVED_POLICY_ID, LEGACY_POLICY_ID, POLICY_ID):
            raise ValueError('Unsupported live UVH-26 policy')
        self.policy_id = policy_id
        self.policy = policy_sha256(self.hz, self.policy_id)
        self._changed.clear()
        self._floor = self._last_vote = 0
        if self.store:
            self.store.begin(session_id, UVH26_MODEL['checkpoint_sha256'], self.policy,
                             self.policy_id, self.tracking())
        self.session = session_id
        self.picture = PictureQuality()
        self.accepted_frames = self.last_frame_id = self.frame_errors = 0
        self.profile = None
        self._last_pts = None
        self.max_gap_ms = self.large_gaps = self.epoch_changes = 0
        self.state, self.error, self.metrics = 'warming', None, {}
        self.revision = self.rejected = 0
        self.epoch = None
        self.rows.clear()
        self.frames.clear()
        self.waiting.clear()

    def bind_profile(self, profile):
        """Pin the worker configuration hash alongside the user settings."""
        if profile is None:
            if self.input_height is not None:
                self.frame_errors += 1
                return False
            return  # Legacy worker or archived trace
        try:
            body = {key: value for key, value in profile.items() if key != 'policy_sha256'}
            digest = hashlib.sha256(json.dumps(body, sort_keys=True, allow_nan=False,
                                              separators=(',', ':')).encode()).hexdigest()
            tracker = body['tracker']
            points = tracker.get('divider', {}).get('points')
            if (profile['policy_sha256'] != digest or body['input_size'] != self.input_size
                    or body.get('input_height') != self.input_height
                    or body['policy_id'] != 'live_motion_v1'
                    or points != self.divider
                    or ('bus_truck_continuity' in tracker) != self.continuity):
                raise ValueError('Worker tracking settings differ from requested configuration')
            self.profile = digest
        except (ValueError, TypeError, AttributeError, KeyError):
            self.frame_errors += 1
            return False
        return True

    def finish(self):
        if self.session:
            self.rejected += sum(len(packet['updates']) for packet in self.waiting)
            if self.frame_errors:
                self.error = self.error or 'frame_writer_rejected'
            self.metrics = dict(self.metrics, accepted_frames=self.accepted_frames, last_frame_id=self.last_frame_id,
                                frame_errors=self.frame_errors,
                                max_gap_ms=self.max_gap_ms, gaps_over_500ms=self.large_gaps,
                                clock_resets=self.epoch_changes)
            if self.store:
                self.store.finish(self.session, rejected=self.rejected, state=self.state,
                                  error=self.error, revision=self._last_vote,
                                  metrics=dict(self.metrics, tracking_sha256=self.profile,
                                               picture_quality=self.picture.snapshot()))
            self.last = dict(session_id=self.session, camera_id=self.camera_id,
                             picture_quality=self.picture.snapshot(),
                             metrics=dict(self.metrics, rejected=self.rejected), state=self.state, error=self.error)
        self.rows.clear()
        self.frames.clear()
        self.waiting.clear()
        self.session = self.epoch = self.error = None
        self.state, self.metrics = 'stopped', {}

    def frame(self, frame, *, admitted=True):
        if frame['session_id'] != self.session:
            return
        if admitted:
            self.picture.observe(frame)
            self.accepted_frames += 1
            self.last_frame_id = frame['frame_id']
        source = frame.get('source_time') or {}
        epoch = source.get('epoch')
        if self.epoch != epoch:
            if self.epoch is not None:
                self.epoch_changes += 1
            self._last_pts = None
            self.frames.clear()
            self.rows.clear()
            self.epoch = epoch
            self._changed.clear()
            self.revision += 1
            self._floor = self.revision
        if not epoch or not 0 <= source.get('relative_seconds', -1) < 2**63 / 1_000_000:
            return
        if admitted:
            pts = round(source['relative_seconds'] * 1_000_000)
            if self._last_pts is not None:
                gap = pts - self._last_pts
                self.max_gap_ms = max(self.max_gap_ms, (gap + 999) // 1000)
                self.large_gaps += int(gap > 500_000)
            self._last_pts = pts
        # The validated host frame omits the redundant observed=true flag.
        ids = {o['track_id'] for o in frame['objects'] if o.get('confirmed') and o.get('observed',True)
               and o['label'] in MOTOR_LABELS}
        self.frames[frame['frame_id']] = (round(source['relative_seconds']*1_000_000), ids)
        if len(self.frames)>192:
            self.frames.popitem(last=False)
        for _ in range(len(self.waiting)):
            self._apply(self.waiting.popleft())

    def packet(self, packet):
        try:
            if not self.session or not _valid(packet, self.session, self.policy, self.policy_id):
                self.rejected += 1
                return
        except (TypeError,ValueError,OverflowError,KeyError):
            self.rejected += 1
            return
        self.state, self.error = packet['state'], packet.get('error')
        self.metrics = packet['metrics']
        self.revision += 1
        if packet['updates']:
            self._apply(packet)

    def _apply(self, packet):
        latest = next(reversed(self.frames),0)
        accepted, waiting = [], []
        for row in packet['updates']:
            key, fid = row['track_id'], row['frame_id']
            if fid>latest:
                waiting.append(row)
                continue
            stamp, ids = self.frames.get(fid,(None,()))
            if (row['epoch'] != self.epoch or key not in ids or row['elapsed_us']!=stamp
                    or row['revision'] <= self.rows.get(key,{}).get('revision',0)):
                self.rejected += 1
                continue
            self._last_vote = max(self._last_vote, row['revision'])
            self._changed[key] = self.revision + 1
            self.rows[key] = row
            self.rows.move_to_end(key)
            if len(self.rows)>512:
                retired, _ = self.rows.popitem(last=False)
                self._changed.pop(retired, None)
            accepted.append(row)
        if waiting:
            if len(self.waiting)==self.waiting.maxlen:
                self.rejected += len(self.waiting[0]['updates'])
            self.waiting.append(dict(packet,updates=waiting))
        if accepted:
            self.revision += 1
            if self.store is not None:
                self.store.submit(dict(packet,updates=accepted))

    def snapshot(self, fresh, *, after_session=None, after_revision=None, totals_only=False):
        result = dict(enabled=self.enabled, session_id=self.session, camera_id=self.camera_id,
            divider=self.divider, divider_camera_id=self.divider_camera_id,
            continuity=self.continuity, delta=False,
            revision=self.revision, state=self.state if self.enabled else 'disabled', error=self.error,
            metrics=dict(self.metrics,rejected=self.rejected), updates=[], last_run=None,
            model_sha256=UVH26_MODEL['checkpoint_sha256'],policy_sha256=self.policy,policy_id=self.policy_id)
        if not self.enabled:
            return result
        if self.session:
            result['picture_quality'] = self.picture.snapshot()
            result['metrics'].update(max_gap_ms=self.max_gap_ms, gaps_over_500ms=self.large_gaps)
            if fresh and self.state in ('running','degraded') and not totals_only:
                delta = (after_session == self.session and type(after_revision) is int
                         and max(self._floor, self.revision - 512) <= after_revision <= self.revision)
                result['delta'] = delta
                result['updates'] = [row for key, row in self.rows.items()
                                     if not delta or self._changed[key] > after_revision]
            elif not fresh or self.state not in ('running', 'degraded'):
                # The client discarded its image/labels. Force the next poll to resync.
                self._floor = self.revision + 1
            if self.store:
                result.update(self.store.snapshot(self.session))
        elif self.last:
            result['last_run'] = dict(self.last)
            if self.store and self.camera_id == self.last['camera_id']:
                result['last_run'].update(self.store.snapshot(self.last['session_id']))
        return result
