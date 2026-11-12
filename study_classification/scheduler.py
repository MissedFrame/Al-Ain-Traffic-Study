"""One bounded asynchronous CPU classifier worker with exclusive crop ownership."""
from __future__ import annotations

from collections import Counter, OrderedDict
from dataclasses import dataclass
import json
import math
import threading
import time

import numpy as np

from .aggregation import source_seconds
from .contracts import JobToken


@dataclass
class _Job:
    token: JobToken
    crop: object
    cost: int
    score: float
    submitted: float


class Scheduler:
    """Nonblocking admission; one pending crop per track, plus one in flight.

    ``submit(True)`` transfers exclusive ownership of an owned readonly crop.
    False leaves ownership with the caller. ``workspace_bytes`` reserves input
    preprocessing allocations for every job; model weights/runtime internals
    are outside this owned-input budget. Adapter must honor that reservation.
    The adapter is CPU-only and verified by its caller before construction.
    ``poll_results`` transfers bounded metadata to the caller's durable handoff.
    """
    def __init__(self, adapter, aggregator, *, active_session_id, active_bundle_id,
                 workspace_bytes, max_outstanding=16, max_owned_bytes=32*1024*1024,
                 max_results=64, max_result_bytes=2*1024*1024, clock=time.monotonic,
                 expected_model_version=None, expected_taxonomy_version=None,
                 expected_preprocessing_sha256=None):
        for value, limit, name in ((max_outstanding, 16, 'outstanding'),
                (max_owned_bytes, 32*1024*1024, 'bytes'), (max_results, 512, 'results'),
                (max_result_bytes, 16*1024*1024, 'result bytes')):
            if type(value) is not int or not 1 <= value <= limit:
                raise ValueError(f'Invalid {name} bound')
        if type(workspace_bytes) is not int or not 0 <= workspace_bytes < max_owned_bytes:
            raise ValueError('Invalid preprocessing workspace reservation')
        self.adapter, self.aggregator = adapter, aggregator
        self.active_session_id, self.active_bundle_id = active_session_id, active_bundle_id
        self.expected_model_version = expected_model_version
        self.expected_taxonomy_version = expected_taxonomy_version
        self.expected_preprocessing_sha256 = expected_preprocessing_sha256 or aggregator.provenance['preprocessing_sha256']
        self.workspace_bytes, self.max_outstanding = workspace_bytes, max_outstanding
        self.max_owned_bytes, self.max_results = max_owned_bytes, max_results
        self.max_result_bytes, self.clock = max_result_bytes, clock
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._pending = OrderedDict()
        self._results = OrderedDict()
        self._result_bytes = 0
        self._inflight = None
        self._owned_bytes = 0
        self._running = True
        self._health = 'ready'
        self.counters = Counter()
        self._thread = threading.Thread(target=self._run, name='study-classifier-cpu', daemon=True)
        self._thread.start()

    def _valid_token(self, token):
        return (isinstance(token, JobToken) and token.session_id == self.active_session_id
                and token.bundle_id == self.active_bundle_id
                and token.preprocessing_sha256 == self.expected_preprocessing_sha256
                and (self.expected_model_version is None or token.classifier_model_version == self.expected_model_version)
                and (self.expected_taxonomy_version is None or token.taxonomy_version == self.expected_taxonomy_version))

    def available_crop_bytes(self, token=None):
        """Nonblocking pre-copy budget for the sole frame-loop producer.

        Pass this result as ``owned_crop_bgr(..., max_bytes=budget)`` and skip
        copying when zero. Between this call and submit only this producer may
        allocate a candidate crop; the worker only releases input ownership.
        This also reserves candidate quality/preprocessing scratch before copy.
        It does not grant a second producer concurrent allocation permission.
        """
        if not self._lock.acquire(blocking=False):
            self.counters['crop_budget_busy_drops'] += 1
            return 0
        try:
            if not self._running:
                return 0
            if token is not None:
                if not self._valid_token(token) or token.observed_label not in ('car','bus','truck','motorcycle'):
                    self.counters['precopy_identity_drops']+=1
                    return 0
                # The single producer cannot race another admission. The worker
                # can only free a slot between this advisory check and submit.
                # A pending replacement needs no extra outstanding-job slot.
                previous=self._pending.get(token.track_key)
                if previous is None and len(self._pending)+int(self._inflight is not None)>=self.max_outstanding:
                    self.counters['precopy_count_drops']+=1
                    return 0
                state=self.aggregator.states.get(self.aggregator._key(token))
                if state is not None:
                    if self.clock()-state.started>=self.aggregator.policy.deadline_seconds:
                        self.counters['precopy_deadline_drops']+=1
                        return 0
                    if len(state.evidence)>=self.aggregator.policy.max_evidence:
                        self.counters['precopy_evidence_complete']+=1
                        return 0
            return max(0, self.max_owned_bytes-self._owned_bytes-self.workspace_bytes)
        finally:
            self._lock.release()

    def observe_not_applicable(self, token):
        """Admit bounded person/bicycle metadata without retaining any pixels."""
        if not self._valid_token(token):
            self.counters['stale_identity_drops'] += 1
            return False
        if token.observed_label not in ('person', 'bicycle'):
            self.counters['invalid_not_applicable_drops'] += 1
            return False
        if not self._lock.acquire(blocking=False):
            self.counters['admission_busy_drops'] += 1
            return False
        try:
            if not self._running:
                self.counters['stopped_drops'] += 1
                return False
            event = self.aggregator.observe(token)
            if self.aggregator._key(token) not in self.aggregator.states:
                self.counters['track_capacity_drops'] += 1
                return False
            self._offer(event)
            if event is not None:
                self.counters['not_applicable_observed'] += 1
            return True
        finally:
            self._lock.release()

    def observe(self, token):
        """Account for confirmed eligible tracks even when no crop can pass.

        This is metadata only: unusable/saturated samples still get bounded
        pending -> unknown state rather than silently leaving the denominator.
        """
        if not self._valid_token(token) or token.observed_label not in ('car','bus','truck','motorcycle'):
            self.counters['invalid_observation_drops']+=1
            return False
        if not self._lock.acquire(blocking=False):
            self.counters['admission_busy_drops']+=1
            return False
        try:
            if not self._running:return False
            event=self.aggregator.observe(token)
            if self.aggregator._key(token) not in self.aggregator.states:
                self.counters['track_capacity_drops']+=1
                return False
            self._offer(event)
            if event is not None:self.counters['eligible_observation_states_created']+=1
            return True
        finally:
            self._lock.release()

    def submit(self, token, owned_crop, *, quality_score=0.):
        if not self._valid_token(token):
            self.counters['stale_identity_drops'] += 1
            return False
        if token.observed_label not in ('car', 'bus', 'truck', 'motorcycle'):
            self.counters['ineligible_drops'] += 1
            return False
        if (not isinstance(owned_crop, np.ndarray) or owned_crop.dtype != np.uint8
                or owned_crop.ndim != 3 or owned_crop.shape[2] != 3
                or min(owned_crop.shape[:2]) < 1 or not owned_crop.flags.owndata
                or not owned_crop.flags.c_contiguous or owned_crop.flags.writeable):
            self.counters['invalid_crop_drops'] += 1
            return False
        if type(quality_score) not in (int, float) or not math.isfinite(quality_score):
            self.counters['invalid_crop_drops'] += 1
            return False
        cost = owned_crop.nbytes + self.workspace_bytes
        if not self._lock.acquire(blocking=False):
            self.counters['admission_busy_drops'] += 1
            return False
        try:
            if not self._running:
                self.counters['stopped_drops'] += 1
                return False
            key = token.track_key
            # The worker may complete evidence or cross a deadline after the
            # producer's advisory pre-copy check. Admission is authoritative.
            state=self.aggregator.states.get(self.aggregator._key(token))
            if state is not None:
                if self.clock()-state.started>=self.aggregator.policy.deadline_seconds:
                    self.counters['admission_deadline_drops']+=1
                    return False
                if len(state.evidence)>=self.aggregator.policy.max_evidence:
                    self.counters['admission_evidence_complete']+=1
                    return False
            previous = self._pending.get(key)
            if previous and (source_seconds(token) <= source_seconds(previous.token)
                    or token.source_frame_id <= previous.token.source_frame_id or quality_score < previous.score):
                self.counters['not_better_drops'] += 1
                return False
            old_cost = previous.cost if previous else 0
            count = len(self._pending) + int(self._inflight is not None) + int(previous is None)
            if count > self.max_outstanding:
                self.counters['count_budget_drops'] += 1
                return False
            if self._owned_bytes-old_cost+cost > self.max_owned_bytes:
                self.counters['byte_budget_drops'] += 1
                return False
            # Reject new track state before retaining its pixels.
            event = self.aggregator.observe(token)
            if self.aggregator._key(token) not in self.aggregator.states:
                self.counters['track_capacity_drops'] += 1
                return False
            if previous:
                previous.crop = None
                self.counters['replacements'] += 1
            self._pending[key] = _Job(token, owned_crop, cost, float(quality_score), self.clock())
            self._owned_bytes += cost-old_cost
            self.counters['accepted'] += 1
            self.counters['peak_owned_bytes'] = max(self.counters['peak_owned_bytes'], self._owned_bytes)
            self.counters['peak_outstanding'] = max(self.counters['peak_outstanding'], count)
            self._offer(event)
            self._wake.set()
            return True
        finally:
            self._lock.release()

    def _offer(self, event):
        if event is None:
            return
        size = len(json.dumps(event, allow_nan=False, separators=(',', ':')).encode('utf-8'))
        if size > 32*1024 or size > self.max_result_bytes:
            self.counters['result_oversize_drops'] += 1
            return
        key = (event['camera_id'], event['session_id'], event['source_track_id'])
        previous = self._results.pop(key, None)
        if previous:
            self._result_bytes -= previous[1]
            self.counters['result_coalesced'] += 1
        while self._results and (len(self._results) >= self.max_results or self._result_bytes+size > self.max_result_bytes):
            _, removed = self._results.popitem(last=False)
            self._result_bytes -= removed[1]
            self.counters['result_capacity_drops'] += 1
        self._results[key] = (event, size, self.clock()+self.aggregator.policy.deadline_seconds)
        self._result_bytes += size
        self.counters['peak_result_bytes'] = max(self.counters['peak_result_bytes'], self._result_bytes)

    def _expire(self):
        now = self.clock()
        for key, (_, size, deadline) in list(self._results.items()):
            if now >= deadline:
                del self._results[key]
                self._result_bytes -= size
                self.counters['result_deadline_drops'] += 1
        for event in self.aggregator.expire():
            self._offer(event)

    def poll_results(self):
        if not self._lock.acquire(blocking=False):
            self.counters['result_poll_busy'] += 1
            return []
        try:
            self._expire()
            events = [value[0] for value in self._results.values()]
            self._results.clear()
            self._result_bytes = 0
            self.counters['results_handed_off'] += len(events)
            return events
        finally:
            self._lock.release()

    def _run(self):
        while True:
            self._wake.wait(.05)
            with self._lock:
                if not self._running:
                    return
                self._expire()
                if not self._pending:
                    self._wake.clear()
                    continue
                _, job = self._pending.popitem(last=False)
                self._inflight = job
            started = self.clock()
            probabilities, failure = None, None
            if started-job.submitted >= self.aggregator.policy.deadline_seconds:
                failure = 'queue_deadline'
            else:
                try:
                    probabilities = self.adapter.predict(job.crop)
                except Exception:
                    # No exception text/pixel payload is put into metadata/logs.
                    failure = 'inference_error'
            finished = self.clock()
            with self._lock:
                try:
                    if not self._running:
                        self.counters['late_after_stop_drops'] += 1
                    elif not self._valid_token(job.token):
                        self.counters['stale_result_drops'] += 1
                    elif finished-job.submitted >= self.aggregator.policy.deadline_seconds:
                        self.counters['job_deadlines'] += 1
                        self._offer(self.aggregator.fail(job.token, 'result_deadline', status='unknown'))
                    elif failure:
                        self._health = 'error'
                        self.counters['inference_errors'] += 1
                        self._offer(self.aggregator.fail(job.token, failure))
                    else:
                        try:
                            event = self.aggregator.consume(job.token, probabilities,
                                inference_ms=max(0., (finished-started)*1000.))
                        except (ValueError, TypeError):
                            self._health = 'error'
                            self.counters['invalid_output_errors'] += 1
                            event = self.aggregator.fail(job.token, 'invalid_probabilities')
                        self._offer(event)
                        self.counters['completed'] += 1
                finally:
                    # No release/undercount while adapter.predict can access it.
                    job.crop = None
                    self._owned_bytes -= job.cost
                    self._inflight = None
                    if not self._running:
                        self._health = 'stopped'

    def snapshot(self):
        with self._lock:
            return {**dict(self.counters), 'queued': len(self._pending),
                'inflight': int(self._inflight is not None), 'owned_bytes': self._owned_bytes,
                'outstanding': len(self._pending)+int(self._inflight is not None),
                'result_count': len(self._results), 'result_bytes': self._result_bytes,
                'track_states': len(self.aggregator.states), 'health': self._health,
                'draining': not self._running and self._inflight is not None,
                'worker_alive': self._thread.is_alive()}

    def stop(self, timeout=.5):
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 <= timeout <= 5:
            raise ValueError('Stop drain interval must be bounded to [0,5] seconds')
        with self._lock:
            self._running = False
            for job in self._pending.values():
                self._offer(self.aggregator.fail(job.token, 'stop_cancelled', status='unknown'))
                job.crop = None
                self._owned_bytes -= job.cost
                self.counters['stop_cancelled'] += 1
            self._pending.clear()
            if self._inflight is not None:
                self._offer(self.aggregator.fail(self._inflight.token, 'stop_draining', status='unknown'))
                self._health = 'draining'
            else:
                self._health = 'stopped'
            # Observation-only states own no job/crop, but must not remain
            # pending forever when all samples were filtered or queue-limited.
            for state in list(self.aggregator.states.values()):
                if state.status=='pending':
                    self._offer(self.aggregator.fail(state.token,'stop_cancelled',status='unknown'))
            self._wake.set()
        self._thread.join(timeout)
        return self.snapshot()
