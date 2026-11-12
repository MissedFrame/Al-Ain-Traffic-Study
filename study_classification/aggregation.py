"""Bounded per-track evidence; arithmetic means never imply independence."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
import math
from numbers import Real
import time

from .contracts import make_assessment, validate_provenance


@dataclass(frozen=True)
class AggregationPolicy:
    min_views: int = 3
    min_separation_seconds: float = .5
    deadline_seconds: float = 5.
    max_evidence: int = 5
    max_tracks: int = 512
    retention_seconds: float = 60.
    min_confidence: float = 1.
    allow_classification: bool = False

    def __post_init__(self):
        if (type(self.min_views) is not int or type(self.max_evidence) is not int
                or not 3 <= self.min_views <= self.max_evidence <= 5):
            raise ValueError('Use three to five independent views')
        if type(self.max_tracks) is not int or not 1 <= self.max_tracks <= 512:
            raise ValueError('Track state cap must be in [1,512]')
        for name in ('min_separation_seconds', 'deadline_seconds', 'retention_seconds'):
            value = getattr(self, name)
            if type(value) not in (float, int) or not math.isfinite(value) or value <= 0:
                raise ValueError('Time bounds must be positive and finite')
        if self.min_separation_seconds < .5 or self.retention_seconds < self.deadline_seconds:
            raise ValueError('Minimum separation is 500ms and retention must cover deadline')
        if type(self.min_confidence) not in (float, int) or not math.isfinite(self.min_confidence) or not 0 <= self.min_confidence <= 1:
            raise ValueError('Invalid confidence threshold')
        if type(self.allow_classification) is not bool:
            raise ValueError('Classification permission must be explicit')


def source_seconds(token):
    return datetime.fromisoformat(token.source_occurred_at.replace('Z', '+00:00')).timestamp()


def valid_probabilities(values):
    try:
        original = tuple(values)
        if any(isinstance(v, bool) or not isinstance(v, Real) for v in original):
            raise ValueError('Probability values must be numeric, never coerced strings/bools')
        result = tuple(float(v) for v in original)
    except (TypeError, ValueError, OverflowError):
        raise ValueError('Expected four finite normalized probabilities') from None
    if (len(result) != 4 or any(not math.isfinite(v) or not 0 <= v <= 1 for v in result)
            or abs(sum(result)-1.) > 1e-5):
        raise ValueError('Expected four finite normalized probabilities')
    return result


@dataclass
class _State:
    token: object
    started: float
    touched: float
    revision: int = 0
    status: str = 'pending'
    evidence: list = field(default_factory=list)
    vectors: list = field(default_factory=list)
    jobs: set = field(default_factory=set)


class TrackAggregator:
    """Mutable internals owned by the scheduler's single synchronization lock.

    ``provenance`` must be supplied by a verified bundle. Rejection confidence
    is a release policy input; these defaults cannot classify any real track.
    Output is incremental metadata, not a persistent exactly-once sink.
    """
    def __init__(self, policy=None, *, provenance, clock=time.monotonic):
        self.policy = policy or AggregationPolicy()
        if not isinstance(self.policy, AggregationPolicy):
            raise TypeError('Expected AggregationPolicy')
        self.provenance = validate_provenance(provenance)
        self.clock = clock
        self.states = OrderedDict()
        self._revision=0
        self.counters = {'state_capacity_drops': 0, 'correlated_views': 0, 'duplicate_results': 0,
                         'expired_tracks': 0, 'stale_evidence': 0}

    def _key(self, token):
        return (*token.track_key, token.bundle_id, token.classifier_model_version,
                token.taxonomy_version, token.preprocessing_sha256)

    def _state(self, token):
        key = self._key(token)
        state = self.states.get(key)
        if state is not None:
            return state
        now = self.clock()
        for old_key, old in list(self.states.items()):
            if now-old.touched >= self.policy.retention_seconds:
                del self.states[old_key]
        if len(self.states) >= self.policy.max_tracks:
            self.counters['state_capacity_drops'] += 1
            return None
        state = _State(token, now, now)
        self.states[key] = state
        return state

    def _event(self, state, token, status, reason, probabilities=None, inference_ms=None):
        self._revision+=1
        state.revision=self._revision
        state.status = status
        state.touched = self.clock()
        state.token = token
        return make_assessment(token, revision=state.revision, status=status, reason=reason,
            probabilities=probabilities, evidence=tuple(item[1] for item in state.evidence),
            inference_ms=inference_ms, provenance=self.provenance)

    def observe(self, token):
        state = self._state(token)
        if state is None or state.revision:
            return None
        if token.observed_label in ('person', 'bicycle'):
            return self._event(state, token, 'not_applicable', 'outside_study')
        return self._event(state, token, 'pending', 'insufficient_views')

    def consume(self, token, probabilities, *, quality_reason='quality_pass_provisional', inference_ms=None):
        vector = valid_probabilities(probabilities)
        state = self._state(token)
        if state is None:
            return None
        if token.observed_label in ('person', 'bicycle'):
            return self._event(state, token, 'not_applicable', 'outside_study')
        if token.job_id in state.jobs:
            self.counters['duplicate_results'] += 1
            return None
        if self.clock()-state.started >= self.policy.deadline_seconds:
            if state.status in ('classified', 'review_required'):
                return None
            return self._event(state, token, 'unknown', 'insufficient_views_timeout')
        instant = source_seconds(token)
        if state.evidence and (instant <= state.evidence[-1][0]
                or token.source_frame_id <= state.evidence[-1][1]['source_frame_id']):
            self.counters['stale_evidence'] += 1
            return None
        if any(abs(instant-t) < self.policy.min_separation_seconds for t, _ in state.evidence):
            self.counters['correlated_views'] += 1
            return None
        if len(state.evidence) >= self.policy.max_evidence:
            return None
        state.jobs.add(token.job_id)
        state.evidence.append((instant, {'source_frame_id': token.source_frame_id,
            'source_occurred_at': token.source_occurred_at, 'quality_reason': quality_reason}))
        state.vectors.append(vector)
        mean = tuple(sum(v[i] for v in state.vectors)/len(state.vectors) for i in range(4))
        tops = {max(range(4), key=lambda i: v[i]) for v in state.vectors}
        if len(tops) > 1:
            status, reason = 'review_required', 'conflicting_evidence'
        elif len(state.vectors) < self.policy.min_views:
            status, reason = 'pending', 'insufficient_views'
        elif not self.policy.allow_classification:
            status, reason = 'review_required', 'release_policy_not_approved'
        elif max(mean) < self.policy.min_confidence:
            status, reason = 'review_required', 'low_confidence'
        else:
            status, reason = 'classified', 'sufficient_evidence'
        return self._event(state, token, status, reason, mean, inference_ms)

    def fail(self, token, reason, *, status='error'):
        if status not in ('error', 'unknown', 'review_required'):
            raise ValueError('Invalid failure status')
        state = self._state(token)
        if state is None:
            return None
        # Valid completed evidence is not erased by a later operational failure.
        if state.status in ('classified', 'review_required'):
            return None
        return self._event(state, token, status, reason)

    def expire(self):
        events = []
        now = self.clock()
        for key, state in list(self.states.items()):
            if state.status == 'pending' and now-state.started >= self.policy.deadline_seconds:
                events.append(self._event(state, state.token, 'unknown', 'insufficient_views_timeout'))
                self.counters['expired_tracks'] += 1
            if now-state.touched >= self.policy.retention_seconds:
                del self.states[key]
        return events

    def clear(self):
        self.states.clear()
