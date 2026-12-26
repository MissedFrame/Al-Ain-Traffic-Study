"""Session-scoped, class-aware motion tracker for normalized detector boxes.

This module deliberately tracks detections only. It never emits a predicted box
as an observation, so downstream persistence only receives real model output.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
import math
from typing import Any, Iterable

import numpy as np
from scipy.optimize import linear_sum_assignment


CLASSES = frozenset({"person", "bicycle", "car", "motorcycle", "bus", "truck"})
ALGORITHM = "motion_v2"
MAX_TRACKS = 512
_INVALID_COST = 1e6
_RECOVERY_IOU = .55
_CLASS_CONTINUITY_IOU = .65
_FOUR_WHEEL_FLICKER_LABELS = frozenset({'car', 'truck'})
_HEAVY_LABELS = frozenset({'bus', 'truck'})
_ROAD_LABELS = _HEAVY_LABELS | {'car'}
_VAN_IOU = .70
_VAN_MIN_HITS = 6
_MOTOR_LABELS = frozenset({'car', 'motorcycle', 'bus', 'truck'})
_RESUME_IOU = .80
_RESUME_MIN_HITS = 2
_RESUME_MARGIN = .10
_HEAVY_IOU = .65
_HEAVY_AMBIGUITY_IOU = .45
_HEAVY_STREAK = 3
_HEAVY_SUSTAINED_GAP = .20
_ESTABLISHED_HITS = 12
_ESTABLISHED_SECONDS = .75
_ESTABLISHED_ALTERNATE_HITS = 2
_ESTABLISHED_IOU = .80
_DIVIDER_MARGIN = .01
_DIVIDER_EPSILON = 1e-12
_DENSE_TENTATIVE_SECONDS = .20
_DENSE_CENTER_LIMIT = .95
_DENSE_GAP_PENALTY = .14
_DENSE_RECOVERY_FLOOR = .25
# For small groups the cached, single-track operations cost less than
# assembling batches. The crossover changes scheduling only.
_BATCH_TRACKS = 8


def validated_divider(points):
    """Normalized endpoints define a straight road median, not a count line."""
    if points is None:
        return None
    if (not isinstance(points, (tuple, list)) or len(points) != 4 or
            not all(type(v) in (float, int) and 0 <= v <= 1 for v in points)):
        raise ValueError('Live divider requires four normalized coordinates')
    x1, y1, x2, y2 = points
    if math.hypot(x2 - x1, y2 - y1) < .01:
        raise ValueError('Live divider endpoints must be distinct and at least 0.01 apart')
    return tuple(map(float, points))


@dataclass
class _Track:
    track_id: int
    label: str
    state: np.ndarray  # cx, cy, w, h, vx, vy, vw, vh (normalized units / second)
    covariance: np.ndarray
    confidence: float
    box: list[float]
    hits: int
    first_frame_id: int
    first_seen_at: str
    first_seen_time: datetime
    last_seen_time: datetime
    last_primary_seen_time: datetime
    state_time: datetime
    confirmed: bool
    divider_side: int = 0
    alternate_hits: int = 0


def _as_utc(value: datetime) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError("timestamp must be a datetime")
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _center_size(box):
    x1, y1, x2, y2 = box
    return (x1 + x2) / 2, (y1 + y2) / 2, x2 - x1, y2 - y1


def _box_measurement(box: Iterable[Any]) -> tuple[np.ndarray, list[float]]:
    numeric = list(map(float, box))
    if len(numeric) != 4:
        raise ValueError("box must contain normalized xyxy coordinates")
    if not all(map(math.isfinite, numeric)):
        raise ValueError("box coordinates must be finite")
    x1, y1, x2, y2 = numeric
    if not (0 <= x1 <= x2 <= 1 and 0 <= y1 <= y2 <= 1):
        raise ValueError("box coordinates must be ordered and within [0, 1]")
    if x2 == x1 or y2 == y1:
        raise ValueError("box must have positive width and height")
    return np.array(_center_size(numeric), dtype=np.float64), numeric


def _intersection_over_union(a: np.ndarray, b: np.ndarray) -> float:
    ax1, ay1, ax2, ay2 = a[0] - a[2] / 2, a[1] - a[3] / 2, a[0] + a[2] / 2, a[1] + a[3] / 2
    bx1, by1, bx2, by2 = b[0] - b[2] / 2, b[1] - b[3] / 2, b[0] + b[2] / 2, b[1] + b[3] / 2
    iw = max(0.0, min(ax2, bx2) - max(ax1, bx1))
    ih = max(0.0, min(ay2, by2) - max(ay1, by1))
    intersection = iw * ih
    union = max(0.0, a[2]) * max(0.0, a[3]) + max(0.0, b[2]) * max(0.0, b[3]) - intersection
    return intersection / union if union > 0 else 0.0


def _pairwise_iou(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """IoU for broadcastable ``(..., 4)`` center/size box arrays."""
    # Broadcast one axis at a time to avoid temporary (tracks, boxes, 2) arrays.
    def overlap(axis):
        x, y = a[..., axis], b[..., axis]
        dx, dy = a[..., axis + 2] / 2, b[..., axis + 2] / 2
        return np.maximum(0.0, np.minimum(x + dx, y + dy) - np.maximum(x - dx, y - dy))

    intersection = overlap(0) * overlap(1)
    area_a = np.maximum(0.0, a[..., 2]) * np.maximum(0.0, a[..., 3])
    area_b = np.maximum(0.0, b[..., 2]) * np.maximum(0.0, b[..., 3])
    union = area_a + area_b - intersection
    return np.divide(intersection, union, out=np.zeros_like(intersection), where=union > 0)


# Vehicles in a frame often share time steps and covariance histories. Cache
# only the exact numeric transform, never a detection, identifier or mean.
_OBSERVATION = np.eye(4, 8, dtype=np.float64)
_NOISE = np.diag([0.012**2, 0.012**2, 0.02**2, 0.02**2])
_IDENTITY = np.eye(8, dtype=np.float64)


@lru_cache(maxsize=128)
def _prediction_matrices(dt: float):
    transition = np.eye(8, dtype=np.float64)
    transition[:4, 4:] = np.eye(4) * dt
    process = np.zeros((8, 8), dtype=np.float64)
    for index, acceleration_variance in enumerate((0.45**2, 0.45**2, 0.12**2, 0.12**2)):
        p = index
        v = index + 4
        process[p, p] = acceleration_variance * dt**4 / 4
        process[p, v] = process[v, p] = acceleration_variance * dt**3 / 2
        process[v, v] = acceleration_variance * dt**2
    transition.setflags(write=False)
    process.setflags(write=False)
    return transition, process


def _kalman_gain(covariance):
    """One Joseph update or a stack of independent updates."""
    innovation_covariance = _OBSERVATION @ covariance @ _OBSERVATION.T + _NOISE
    gain = covariance @ _OBSERVATION.T @ np.linalg.inv(innovation_covariance)
    # Joseph form keeps the covariance symmetric/positive under roundoff.
    residual = _IDENTITY - gain @ _OBSERVATION
    updated = residual @ covariance @ residual.swapaxes(-1, -2) + gain @ _NOISE @ gain.swapaxes(-1, -2)
    return gain, updated


@lru_cache(maxsize=1024)
def _correction_matrices(key: bytes):
    gain, updated = _kalman_gain(np.frombuffer(key, dtype=np.float64).reshape(8, 8))
    gain.setflags(write=False)
    updated.setflags(write=False)
    return gain, updated


@lru_cache(maxsize=1024)
def _position_inverse(key: bytes):
    # Keep the same scalar SVD and gate arithmetic, even for close decisions.
    cov = np.frombuffer(key, dtype=np.float64).reshape(2, 2)
    inverse = np.linalg.pinv(cov + _NOISE[:2, :2])
    inverse.setflags(write=False)
    return inverse


class MotionTracker:
    """Kalman motion prediction with class-gated global assignment.

    ``max_lost_seconds`` bounds confirmed-track reacquisition. Tentative tracks
    expire after 0.3 seconds; ``min_hits`` controls confirmation. IDs come from
    the caller's session-local generator and are never reused by this tracker.
    """

    algorithm = ALGORITHM

    def __init__(self, max_lost_seconds: float = 1.5, min_hits: int = 3,
                 min_confidence: float = 0.27, *, recovery_min_confidence: float | None = None,
                 confirmed_relative_center_limit: float | None = None, car_truck_continuity: bool = False,
                 live_continuity: bool = False, live_divider=None, dense_traffic: bool = False,
                 protect_recent: bool = False):
        if not math.isfinite(max_lost_seconds) or max_lost_seconds <= 0:
            raise ValueError("max_lost_seconds must be finite and positive")
        if min_hits < 1:
            raise ValueError("min_hits must be at least one")
        if not math.isfinite(min_confidence) or not 0 <= min_confidence <= 1:
            raise ValueError("min_confidence must be finite and within [0, 1]")
        if recovery_min_confidence is not None and (
            not math.isfinite(recovery_min_confidence) or not 0 <= recovery_min_confidence < min_confidence
        ):
            raise ValueError("recovery_min_confidence must be below the primary confidence floor")
        if confirmed_relative_center_limit is not None and (
            not math.isfinite(confirmed_relative_center_limit) or confirmed_relative_center_limit <= 0
        ):
            raise ValueError("confirmed_relative_center_limit must be finite and positive")
        if type(car_truck_continuity) is not bool:
            raise ValueError("car_truck_continuity must be boolean")
        if type(dense_traffic) is not bool:
            raise ValueError("dense_traffic must be boolean")
        if type(protect_recent) is not bool:
            raise ValueError("protect_recent must be boolean")
        self.protect_recent = protect_recent
        self.dense_traffic = dense_traffic
        self.max_lost_seconds = float(max_lost_seconds)
        self.min_hits = int(min_hits)
        self.min_confidence = float(min_confidence)
        # The field detector already returns these observations. They may
        # extend a uniquely matched confirmed vehicle, never start a track.
        if dense_traffic and recovery_min_confidence is None and min_confidence > _DENSE_RECOVERY_FLOOR:
            recovery_min_confidence = _DENSE_RECOVERY_FLOOR
        self.recovery_min_confidence = recovery_min_confidence
        self.confirmed_relative_center_limit = confirmed_relative_center_limit
        self.car_truck_continuity = car_truck_continuity
        self.tentative_lost_seconds = 0.3
        self.recent_overlap_seconds = 0.12
        self.recent_overlap_iou = 0.38
        # Confidence resolves close geometric matches only. An unconditional
        # high-score-first pass can hand a nearby entrant an established ID.
        # Neither value raises the detection or new-track confidence floor.
        self.high_confidence = 0.6
        self.high_confidence_cost_discount = 0.2
        self.stale_track_gate_after_seconds = 0.25
        self.max_tracks = MAX_TRACKS
        self._tracks: dict[int, _Track] = {}
        self._last_timestamp: datetime | None = None
        self._last_frame_id: int | None = None
        self._last_allocated_id = 0
        self.configure_live(live_continuity, live_divider)

    def configure_live(self, continuity, divider, *, experimental_heavy=False):
        if self._last_frame_id is not None:
            raise ValueError('Cannot change geometry or association policy during tracking')
        if type(continuity) is not bool or (continuity and self.car_truck_continuity):
            raise ValueError('Expected a boolean and a single cross-label policy')
        if type(experimental_heavy) is not bool or (experimental_heavy and not continuity):
            raise ValueError('The heavy comparison requires live continuity')
        self.live_divider = validated_divider(divider)
        self.live_continuity = continuity
        self.experimental_heavy = experimental_heavy

    def _side(self, box):
        if not self.live_divider:
            return 0
        x1, y1, x2, y2 = self.live_divider
        dx, dy = x2 - x1, y2 - y1
        distance = (dx * (box[3] - y1) - dy * ((box[0] + box[2]) / 2 - x1)) / math.hypot(dx, dy)
        # A decimal boundary such as .51 - .50 is slightly larger than .01.
        if abs(distance) <= _DIVIDER_MARGIN + _DIVIDER_EPSILON:
            return 0
        return 1 if distance > 0 else -1

    def _same_side(self, tracks, indices, parsed):
        anchors = np.asarray([t.divider_side for t in tracks])
        sides = np.asarray([self._side(parsed[i][2]) for i in indices])
        return anchors[:, None] * sides[None, :] >= 0

    @property
    def config(self) -> dict[str, Any]:
        configuration = {
            "algorithm": self.algorithm,
            "max_lost_seconds": self.max_lost_seconds,
            "tentative_lost_seconds": self.tentative_lost_seconds,
            "min_hits": self.min_hits,
            "min_confidence": self.min_confidence,
            "recent_overlap_seconds": self.recent_overlap_seconds,
            "recent_overlap_iou": self.recent_overlap_iou,
            "recent_predicted_overlap": True,
            "high_confidence": self.high_confidence,
            "high_confidence_cost_discount": self.high_confidence_cost_discount,
            "duplicate_birth_policy": "exact_same_class_box",
            "stale_track_gate_after_seconds": self.stale_track_gate_after_seconds,
            "max_tracks": self.max_tracks,
            "classes": sorted(CLASSES),
        }
        if self.protect_recent:
            configuration["protect_recent"] = dict(
                policy_id="recent_motor_priority_v1", min_predicted_iou=.70, min_last_iou=.50,
                competitor_iou=.45, max_disjoint_iou=.10, motor_recovery_only=True)
        if self.dense_traffic:
            configuration["dense_traffic"] = dict(
                policy_id="recent_motor_association_v1",
                tentative_gap_seconds=_DENSE_TENTATIVE_SECONDS,
                predicted_center_limit=_DENSE_CENTER_LIMIT,
                max_gap_penalty=_DENSE_GAP_PENALTY,
                recovery_motor_only=True,
            )
        if self.recovery_min_confidence is not None:
            configuration["confirmed_recovery"] = {
                "min_confidence": self.recovery_min_confidence,
                "max_gap_seconds": self.recent_overlap_seconds,
                "min_predicted_iou": _RECOVERY_IOU,
                "max_high_observation_iou": _RECOVERY_IOU,
                "requires_unique_same_class_pair": True,
            }
        if self.confirmed_relative_center_limit is not None:
            configuration['confirmed_relative_center_limit'] = self.confirmed_relative_center_limit
        if self.car_truck_continuity:
            configuration['car_truck_continuity'] = {'min_predicted_iou': _CLASS_CONTINUITY_IOU,
                'max_gap_seconds': self.recent_overlap_seconds, 'requires_unique_cross_label_pair': True}
        if self.live_continuity:
            configuration['vehicle_label_continuity'] = dict(policy_id='unique_car_heavy_v1',
                min_predicted_iou=_VAN_IOU, min_hits=_VAN_MIN_HITS,
                max_gap_seconds=self.recent_overlap_seconds, ambiguity_iou=_HEAVY_AMBIGUITY_IOU)
            configuration['duplicate_birth_policy'] = 'exact_same_class_or_coincident_motor_box_v1'
            configuration['interruption_recovery'] = dict(policy_id='unique_heavy_restart_v1',
                min_hits=_RESUME_MIN_HITS, min_predicted_iou=_RESUME_IOU,
                min_advantage=_RESUME_MARGIN, requires_stale_match=True,
                max_gap_seconds=self.recent_overlap_seconds, stale_after_seconds=self.stale_track_gate_after_seconds)
            configuration['bus_truck_continuity'] = dict(min_predicted_iou=_HEAVY_IOU,
                max_gap_seconds=self.recent_overlap_seconds, ambiguity_iou=_HEAVY_AMBIGUITY_IOU,
                confirmed_only=True, requires_unique_cross_label_pair=True,
                policy_id='bus_truck_v2', sustained_hits=_HEAVY_STREAK,
                sustained_gap_seconds=_HEAVY_SUSTAINED_GAP)
            if self.experimental_heavy:
                configuration['bus_truck_continuity'].update(
                    policy_id='experimental_heavy_v3', established_hits=_ESTABLISHED_HITS,
                    established_age_seconds=_ESTABLISHED_SECONDS,
                    established_alternate_hits=_ESTABLISHED_ALTERNATE_HITS,
                    established_min_iou=_ESTABLISHED_IOU)
        if self.live_divider:
            configuration['divider'] = dict(points=list(self.live_divider), anchor='bottom_center',
                                             margin=_DIVIDER_MARGIN, boundary_epsilon=_DIVIDER_EPSILON)
        return configuration

    def reset(self) -> None:
        """Clear session state; the external ID generator remains authoritative."""
        self._tracks.clear()
        self._last_timestamp = None
        self._last_frame_id = None

    def update(
        self,
        detections: list[dict[str, Any]],
        frame_id: int,
        timestamp: datetime,
        id_generator: Any,
    ) -> dict[str, Any]:
        if isinstance(frame_id, bool) or not isinstance(frame_id, (int, np.integer)) or frame_id < 0:
            raise ValueError("frame_id must be a nonnegative integer")
        if self._last_frame_id is not None and frame_id <= self._last_frame_id:
            raise ValueError("frame_id must increase strictly within a session")
        now = _as_utc(timestamp)
        # Camera timestamps can jump backwards after source/driver clock resets.
        # Clamp processing time so a clock correction cannot reverse track age.
        if self._last_timestamp is not None and now < self._last_timestamp:
            now = self._last_timestamp

        parsed: list[tuple[dict[str, Any], np.ndarray, list[float], str, float]] = []
        low_confidence = []
        for detection in detections:
            label = detection.get("label")
            if not isinstance(label, str) or label not in CLASSES:
                raise ValueError(f"unsupported road-user label: {label!r}")
            confidence = float(detection["confidence"])
            if not math.isfinite(confidence) or not 0 <= confidence <= 1:
                raise ValueError("confidence must be finite and within [0, 1]")
            measurement, box = _box_measurement(detection["box"])
            if confidence < self.min_confidence:
                if self.recovery_min_confidence is None or confidence < self.recovery_min_confidence:
                    continue
                if (self.dense_traffic or self.protect_recent) and label not in _MOTOR_LABELS:
                    continue
                low_confidence.append(len(parsed))
            parsed.append((detection, measurement, box, label, confidence))

        self._last_frame_id = int(frame_id)
        self._last_timestamp = now

        expired: list[int] = []
        current = list(self._tracks.values())
        self._predict_tracks(current, now)
        for track in current:
            age = max(0.0, (now - track.last_seen_time).total_seconds())
            lifetime = self.max_lost_seconds if track.confirmed else self.tentative_lost_seconds
            if age > lifetime:
                expired.append(track.track_id)
                del self._tracks[track.track_id]

        unmatched = set(range(len(parsed))) - set(low_confidence)
        observed: dict[int, tuple[dict[str, Any], list[float], float, int]] = {}

        def observe(track, detection_index, *, corrected=False):
            detection, measurement, box, _, confidence = parsed[detection_index]
            if not corrected:
                self._correct(track, measurement, now)
            if confidence >= self.min_confidence:
                track.last_primary_seen_time = now
            track.confidence = confidence
            track.box = box
            if self.live_continuity and track.label in _HEAVY_LABELS:
                alternate = detection['label'] != track.label
                if self.experimental_heavy:
                    alternate = alternate and detection['label'] in _HEAVY_LABELS
                track.alternate_hits = min(_HEAVY_STREAK, track.alternate_hits + 1) if alternate else 0
            if self.live_divider:
                track.divider_side = self._side(box) or track.divider_side
            track.hits += 1
            track.confirmed = track.hits >= self.min_hits
            observed[track.track_id] = (detection, box, confidence, track.hits)

        # A stale pre-interruption ID must not reclaim a vehicle that already
        # restarted under the alternate heavy label. Never use a predicted
        # box as an observation, even when both trajectories line up.
        if self.live_continuity:
            for track, index in self._resume_heavy(unmatched, parsed, now):
                observe(track, index)
                unmatched.remove(index)

        # Remaining confirmed tracks get first claim on detections.
        for confirmed_phase in (True, False):
            tracks = [track for track in self._tracks.values()
                      if track.confirmed is confirmed_phase and track.track_id not in observed]
            detection_indices = sorted(unmatched)
            matches = self._assign(tracks, detection_indices, parsed, now)
            # Hungarian assignment is one-to-one. Correct this phase together,
            # then apply lifecycle and class transitions in the original order.
            batched = len(matches) >= _BATCH_TRACKS
            if batched:
                self._correct_tracks([t for t, _ in matches], [parsed[i][1] for _, i in matches], now)
            for track, detection_index in matches:
                observe(track, detection_index, corrected=batched)
                unmatched.remove(detection_index)
            if confirmed_phase and self.live_continuity and unmatched:
                for track, detection_index in self._continue_heavy(unmatched, parsed, observed, now):
                    observe(track, detection_index)
                    unmatched.remove(detection_index)
            if confirmed_phase and self.car_truck_continuity:
                recently_unmatched = [track for track in tracks if track.track_id not in observed
                    and track.label in _FOUR_WHEEL_FLICKER_LABELS
                    and (now - track.last_seen_time).total_seconds() <= self.recent_overlap_seconds]
                remaining = [index for index in sorted(unmatched) if parsed[index][3] in _FOUR_WHEEL_FLICKER_LABELS]
                for track, detection_index in self._continue_cross_label(recently_unmatched, remaining, parsed):
                    observe(track, detection_index)
                    unmatched.remove(detection_index)

        if low_confidence:
            recently_unmatched = [track for track in self._tracks.values()
                                  if track.confirmed and track.track_id not in observed
                                  and (now - track.last_primary_seen_time).total_seconds() <= self.recent_overlap_seconds]
            for track, detection_index in self._recover(recently_unmatched, low_confidence, parsed, observed, now):
                observe(track, detection_index)

        if self.live_continuity:
            for track in self._tracks.values():
                if track.track_id not in observed:
                    # A miss can preserve only a two-hit hint, never the
                    # weaker IoU gate allowed for an uninterrupted streak.
                    if (self.experimental_heavy and track.alternate_hits >= _ESTABLISHED_ALTERNATE_HITS
                            and self._established(track)
                            and (now - track.last_seen_time).total_seconds() <= _HEAVY_SUSTAINED_GAP
                            and not any(label in _ROAD_LABELS and _intersection_over_union(
                                track.state[:4], box) >= _HEAVY_AMBIGUITY_IOU
                                for _, box, _, label, _ in parsed)):
                        track.alternate_hits = _ESTABLISHED_ALTERNATE_HITS
                    else:
                        track.alternate_hits = 0

        # Unmatched valid detections start tentative tracks. At capacity, evict
        # the stalest tentative/lost track first; if all slots are live confirmed
        # tracks, leave the new detection untracked rather than corrupt identity.
        def birth_key(label, box):
            # Apply deduplication only to new IDs, never to two established
            # road users. A rider and a motorcycle can share a box.
            if self.live_continuity and label in _MOTOR_LABELS:
                return ('motor', *box)
            return (label, *box)

        occupied_boxes = {birth_key(item[0]["label"], item[1]) for item in observed.values()}
        for detection_index in sorted(unmatched, key=lambda index: (-parsed[index][4], index)):
            detection, measurement, box, label, confidence = parsed[detection_index]
            box_key = birth_key(label, box)
            if box_key in occupied_boxes:
                continue
            if len(self._tracks) >= self.max_tracks:
                candidate = self._eviction_candidate(now)
                if candidate is None:
                    continue
                expired.append(candidate)
                del self._tracks[candidate]
            track_id = int(next(id_generator))
            if track_id <= self._last_allocated_id:
                raise ValueError("id_generator must produce strictly increasing session IDs")
            self._last_allocated_id = track_id
            seen_at = now.isoformat().replace("+00:00", "Z")
            track = _Track(
                track_id=track_id,
                label=label,
                state=np.r_[measurement, np.zeros(4, dtype=np.float64)],
                covariance=np.diag([0.01**2, 0.01**2, 0.015**2, 0.015**2,
                                    0.35**2, 0.35**2, 0.1**2, 0.1**2]),
                confidence=confidence,
                box=box,
                hits=1,
                first_frame_id=int(frame_id),
                first_seen_at=seen_at,
                first_seen_time=now,
                last_seen_time=now,
                last_primary_seen_time=now,
                state_time=now,
                confirmed=self.min_hits <= 1,
                divider_side=self._side(box),
            )
            self._tracks[track_id] = track
            observed[track_id] = (detection, box, confidence, 1)
            occupied_boxes.add(box_key)

        objects: list[dict[str, Any]] = []
        for track_id in sorted(observed):
            detection, box, confidence, hits = observed[track_id]
            track = self._tracks[track_id]
            objects.append({
                "track_id": track_id,
                "label": track.label,
                "confidence": confidence,
                "box": list(box),
                "confirmed": track.confirmed,
                "track_hits": hits,
                "first_frame_id": track.first_frame_id,
                "first_seen_at": track.first_seen_at,
            })
            if self.car_truck_continuity or self.live_continuity:
                objects[-1]['detector_label'] = detection['label']
        return {
            "objects": objects,
            "ended_ids": sorted(set(expired)),
            # The caller should serialize this effective monotonic timestamp
            # with the frame so first_seen_at never appears to be in its future.
            "timestamp": now.isoformat().replace("+00:00", "Z"),
        }

    def _transition(self, previous: datetime, now: datetime):
        dt = max(0.0, (now - previous).total_seconds())
        # Bound a single numerical prediction step; track lifetime still uses
        # the true timestamp delta and expires before stale identities can persist.
        dt = min(dt, max(0.0, self.max_lost_seconds) + self.tentative_lost_seconds)
        return _prediction_matrices(dt)

    def _predict_tracks(self, tracks: list[_Track], now: datetime) -> None:
        if len(tracks) < _BATCH_TRACKS or any(t.state_time != tracks[0].state_time for t in tracks):
            for track in tracks:
                self._predict(track, now)
            return
        # A common clock permits one batch of independent matrix-vector
        # products. Keep the column dimension to preserve operation order.
        transition, process = self._transition(tracks[0].state_time, now)
        states = (transition @ np.asarray([t.state for t in tracks])[..., None])[..., 0]
        covariances = transition @ np.asarray([t.covariance for t in tracks]) @ transition.T + process
        states[:, 2:4] = np.maximum(states[:, 2:4], 1e-4)
        for track, state, covariance in zip(tracks, states, covariances, strict=True):
            track.state, track.covariance, track.state_time = state, covariance, now

    def _predict(self, track: _Track, now: datetime) -> None:
        transition, process = self._transition(track.state_time, now)
        track.state = transition @ track.state
        track.state[2:4] = np.maximum(track.state[2:4], 1e-4)
        track.covariance = transition @ track.covariance @ transition.T + process
        track.state_time = now

    @staticmethod
    def _correct_tracks(tracks: list[_Track], measurements: list[np.ndarray], now: datetime) -> None:
        states = np.asarray([t.state for t in tracks])
        innovation = np.asarray(measurements)[..., None] - _OBSERVATION @ states[..., None]
        gain, covariances = _kalman_gain(np.asarray([t.covariance for t in tracks]))
        states += (gain @ innovation)[..., 0]
        states[:, 2:4] = np.maximum(states[:, 2:4], 1e-4)
        for track, state, covariance in zip(tracks, states, covariances, strict=True):
            track.state, track.covariance = state, covariance
            track.last_seen_time = track.state_time = now

    @staticmethod
    def _correct(track: _Track, measurement: np.ndarray, now: datetime) -> None:
        innovation = measurement - _OBSERVATION @ track.state
        gain, covariance = _correction_matrices(track.covariance.tobytes())
        track.state = track.state + gain @ innovation
        track.covariance = covariance.copy()
        track.state[2:4] = np.maximum(track.state[2:4], 1e-4)
        track.last_seen_time = now
        track.state_time = now

    def _assign(
        self,
        tracks: list[_Track],
        detection_indices: list[int],
        parsed: list[tuple[dict[str, Any], np.ndarray, list[float], str, float]],
        now: datetime,
    ) -> list[tuple[_Track, int]]:
        if not tracks or not detection_indices:
            return []
        costs = self._pairwise_cost_matrix(tracks, detection_indices, parsed, now)
        confidence_discount = np.asarray([
            self.high_confidence_cost_discount if parsed[index][4] >= self.high_confidence else 0.0
            for index in detection_indices
        ], dtype=np.float64)
        # Use a proportional discount so an exact geometric match still wins
        # over a slightly offset high-confidence entrant. An additive bonus
        # would make that wrong pair cheaper than a zero-cost exact match.
        # Mask invalid original geometry before assignment: confidence
        # must not rescue an invalid pair or let it consume another track's box.
        assignment_costs = np.where(costs < 0.9, costs * (1.0 - confidence_discount[None, :]), _INVALID_COST)
        rows, columns = linear_sum_assignment(assignment_costs)
        return [
            (tracks[row], detection_indices[column])
            for row, column in zip(rows.tolist(), columns.tolist())
            if costs[row, column] < 0.9
        ]

    @staticmethod
    def _unique_pairs(eligible, tracks, detection_indices):
        unique = eligible & (eligible.sum(axis=1)[:, None] == 1) & (eligible.sum(axis=0)[None, :] == 1)
        return [(tracks[row], detection_indices[column]) for row, column in np.argwhere(unique)]

    def _continue_cross_label(self, tracks, detection_indices, parsed):
        if not tracks or not detection_indices:
            return []
        predicted = np.asarray([track.state[:4] for track in tracks], dtype=np.float64)
        measured = np.asarray([parsed[index][1] for index in detection_indices], dtype=np.float64)
        track_labels = np.asarray([track.label for track in tracks])
        detected_labels = np.asarray([parsed[index][3] for index in detection_indices])
        eligible = (_pairwise_iou(predicted[:, None, :], measured[None, :, :]) >= _CLASS_CONTINUITY_IOU)
        eligible &= track_labels[:, None] != detected_labels[None, :]
        if self.live_divider:
            eligible &= self._same_side(tracks, detection_indices, parsed)
        return self._unique_pairs(eligible, tracks, detection_indices)

    def _resume_heavy(self, unmatched, parsed, now):
        """Prefer a unique post-gap trajectory over a stale same-label match.

        Never join the two histories. The current detector box can only extend
        a recently observed ID born after the old ID disappeared. Tracks that
        coexisted, a single new hit, or competing nearby boxes veto recovery.
        """
        indices = [i for i in sorted(unmatched) if parsed[i][3] in _HEAVY_LABELS]
        if not indices:
            return []
        heavy = [t for t in self._tracks.values() if t.label in _HEAVY_LABELS]
        stale = [t for t in heavy if t.confirmed and
                 (now - t.last_seen_time).total_seconds() > self.stale_track_gate_after_seconds]
        if not stale:
            return []
        recent = [t for t in heavy if (now - t.last_seen_time).total_seconds() <= self.stale_track_gate_after_seconds]
        if not recent:
            return []
        measured = np.asarray([parsed[i][1] for i in indices])
        predicted = np.asarray([t.state[:4] for t in recent + stale])
        overlap = _pairwise_iou(predicted[:, None, :], measured[None, :, :])
        if self.live_divider:
            overlap *= self._same_side(recent + stale, indices, parsed)
        fresh = overlap[:len(recent)] >= _HEAVY_AMBIGUITY_IOU
        # Any positive predicted overlap can satisfy the ordinary stale
        # geometry gate. Check the actual assignment cost before intervening.
        previous = overlap[len(recent):] > 0
        unique = ((fresh.sum(axis=0) == 1) & (previous.sum(axis=0) == 1))[None, :] & (
            fresh.sum(axis=1)[:, None] == 1)
        pairs = []
        for row, col in np.argwhere(unique & (overlap[:len(recent)] >= _RESUME_IOU)):
            track, index = recent[row], indices[col]
            prior = previous[:, col].argmax()
            old = stale[prior]
            if (track.label != parsed[index][3] == old.label
                    and previous[prior].sum() == 1
                    and overlap[row, col] - overlap[len(recent)+prior, col] >= _RESUME_MARGIN
                    and (track.first_seen_time - old.last_seen_time).total_seconds() > self.stale_track_gate_after_seconds
                    and track.hits >= _RESUME_MIN_HITS
                    and (now - track.last_seen_time).total_seconds() <= self.recent_overlap_seconds
                    and self._pairwise_cost_matrix([old], [index], parsed, now)[0, 0] < .9):
                pairs.append((track, index))
        return pairs

    @staticmethod
    def _established(track):
        return (track.hits >= _ESTABLISHED_HITS
                and (track.last_seen_time - track.first_seen_time).total_seconds() >= _ESTABLISHED_SECONDS)

    def _continue_heavy(self, unmatched, parsed, observed, now):
        """Bridge bus/truck and high-overlap car/heavy flicker after ordinary assignment.

        Even tentative or already matched neighbours veto an ambiguous bridge.
        Keep the original track label and report the raw detector label separately.
        """
        candidates = {parsed[i][3] for i in unmatched} & _ROAD_LABELS
        if not candidates or (candidates == {'car'} and not any(
                t.label in _HEAVY_LABELS and t.track_id not in observed for t in self._tracks.values())):
            return []
        tracks = [t for t in self._tracks.values() if t.label in _ROAD_LABELS and
                  (now - t.last_seen_time).total_seconds() <= _HEAVY_SUSTAINED_GAP]
        if not any(t.confirmed and t.track_id not in observed for t in tracks):
            return []
        indices = [i for i, item in enumerate(parsed) if item[3] in _ROAD_LABELS]
        predicted = np.asarray([t.state[:4] for t in tracks])
        measured = np.asarray([parsed[i][1] for i in indices])
        overlap = _pairwise_iou(predicted[:, None, :], measured[None, :, :])
        near = overlap >= _HEAVY_AMBIGUITY_IOU
        if self.live_divider:
            near &= self._same_side(tracks, indices, parsed)
        unique = (near.sum(axis=0)[None, :] == 1) & (near.sum(axis=1)[:, None] == 1)
        pairs = []
        for row, col in np.argwhere((overlap >= _HEAVY_IOU) & near & unique):
            track, index = tracks[row], indices[col]
            if (not track.confirmed or track.track_id in observed or index not in unmatched
                    or track.label == parsed[index][3]):
                continue
            # Only a sustained run of the same alternate detector label may
            # span a slightly larger decode gap. Never relax geometric gates.
            gap = (now - track.last_seen_time).total_seconds()
            labels = {track.label, parsed[index][3]}
            if 'car' in labels:
                # Vans can alternate between these detector labels right at
                # the line. Never extend this bridge across a missing interval.
                if (track.hits >= _VAN_MIN_HITS and gap <= self.recent_overlap_seconds
                        and overlap[row, col] >= _VAN_IOU):
                    pairs.append((track, index))
            elif labels == _HEAVY_LABELS and (
                    gap <= self.recent_overlap_seconds or track.alternate_hits >= _HEAVY_STREAK
                    or (self.experimental_heavy and track.alternate_hits == _ESTABLISHED_ALTERNATE_HITS
                        and self._established(track) and overlap[row, col] >= _ESTABLISHED_IOU)):
                pairs.append((track, index))
        return pairs

    def _recover(self, tracks, detection_indices, parsed, observed, now):
        """Admit only a unique strong low-score observation for a confirmed track."""
        if not tracks:
            return []
        costs = self._pairwise_cost_matrix(tracks, detection_indices, parsed, now)
        predicted = np.asarray([track.state[:4] for track in tracks], dtype=np.float64)
        measured = np.asarray([parsed[index][1] for index in detection_indices], dtype=np.float64)
        iou = _pairwise_iou(predicted[:, None, :], measured[None, :, :])
        eligible = (costs < .9) & (iou >= _RECOVERY_IOU)
        if self.dense_traffic or self.protect_recent:
            # Include pending births and alternate raw motor labels. Detector
            # flicker must not create a second weak car observation for a
            # truck already present in the primary set.
            primary = [box for _, box, _, label, score in parsed
                       if label in _MOTOR_LABELS and score >= self.min_confidence]
            if primary:
                duplicates = _pairwise_iou(measured[:, None, :], np.asarray(primary)[None, :, :])
                eligible &= ~(duplicates >= _RECOVERY_IOU).any(axis=1)[None, :]
        elif observed:
            primary = np.asarray([_box_measurement(row[1])[0] for row in observed.values()])
            primary_labels = np.asarray([row[0]['label'] for row in observed.values()])
            labels = np.asarray([parsed[index][3] for index in detection_indices])
            duplicates = ((_pairwise_iou(measured[:, None, :], primary[None, :, :]) >= _RECOVERY_IOU)
                          & (labels[:, None] == primary_labels[None, :])).any(axis=1)
            eligible &= ~duplicates[None, :]
        return self._unique_pairs(eligible, tracks, detection_indices)

    def _pairwise_cost_matrix(
        self,
        tracks: list[_Track],
        detection_indices: list[int],
        parsed: list[tuple[dict[str, Any], np.ndarray, list[float], str, float]],
        now: datetime,
    ) -> np.ndarray:
        """Build the existing scalar-reference assignment costs in batches."""
        costs = np.full((len(tracks), len(detection_indices)), _INVALID_COST, dtype=np.float64)
        if not tracks or not detection_indices:
            return costs
        # Keep each track covariance inverse identical to the scalar reference,
        # then build all track/detection distances and IoUs with broadcast NumPy
        # operations. This avoids Python work for every candidate pair while
        # preserving the existing gates and cost matrix for Hungarian matching.
        predicted = np.asarray([track.state[:4] for track in tracks], dtype=np.float64)
        if self.dense_traffic or len(tracks) >= _BATCH_TRACKS:
            covariances = np.asarray([t.covariance[:2, :2] for t in tracks], dtype=np.float64)
            inverses = np.linalg.pinv(covariances + _NOISE[:2, :2])
        else:
            inverses = np.asarray([_position_inverse(t.covariance[:2, :2].tobytes()) for t in tracks])
        ages = np.asarray([
            max(0.0, (now - track.last_seen_time).total_seconds()) for track in tracks
        ], dtype=np.float64)
        last_boxes = np.asarray([_center_size(track.box) for track in tracks], dtype=np.float64)
        measurements = np.asarray([parsed[index][1] for index in detection_indices], dtype=np.float64)
        track_labels = np.asarray([track.label for track in tracks], dtype=object)
        detection_labels = np.asarray([parsed[index][3] for index in detection_indices], dtype=object)

        delta = measurements[None, :, :2] - predicted[:, None, :2]
        # Batched 1x2 @ 2x2 @ 2x1 mirrors the original scalar operation order.
        mahalanobis = np.matmul(
            np.matmul(delta[..., None, :], inverses[:, None, :, :]),
            delta[..., :, None],
        )[..., 0, 0]
        predicted_iou = _pairwise_iou(predicted[:, None, :], measurements[None, :, :])
        last_box_iou = _pairwise_iou(last_boxes[:, None, :], measurements[None, :, :])

        pred_area = np.maximum(predicted[:, 2] * predicted[:, 3], 1e-6)[:, None]
        det_area = np.maximum(measurements[:, 2] * measurements[:, 3], 1e-6)[None, :]
        size_ratio = np.maximum(pred_area, det_area) / np.minimum(pred_area, det_area)

        same_class = track_labels[:, None] == detection_labels[None, :]
        recent_overlap = (
            (mahalanobis > 16.0)
            & (ages[:, None] <= self.recent_overlap_seconds)
            & (np.maximum(last_box_iou, predicted_iou) >= self.recent_overlap_iou)
        )
        motion_gate = (mahalanobis <= 16.0) | recent_overlap
        eligible = same_class & motion_gate & (size_ratio <= 9.0)
        if self.live_divider:
            eligible &= self._same_side(tracks, detection_indices, parsed)

        confirmed = np.asarray([
            track.confirmed for track in tracks
        ], dtype=bool)[:, None]
        if self.confirmed_relative_center_limit is not None:
            scale = np.maximum(predicted[:, None, 2:4], measurements[None, :, 2:4])
            close = np.all(np.abs(delta) <= self.confirmed_relative_center_limit * scale, axis=2)
            eligible &= ~confirmed | close
        if self.protect_recent and tracks[0].confirmed and len(tracks) > 1:
            # A maximum-cardinality assignment can give a van's box to a
            # disjoint lost car and move the van to an adjacent new arrival.
            # Veto only disjoint claims on a unique, tightly supported match.
            # Never add a match or substitute a predicted observation.
            recent = ages[:, None] <= self.recent_overlap_seconds
            motor = np.asarray([t.label in _MOTOR_LABELS for t in tracks])[:, None]
            # An established truck can be detected as a car. Allow the
            # ordinary cross-label pass to evaluate this observation under
            # its own uniqueness, overlap and lifetime requirements.
            plausible = eligible & motor
            if self.live_continuity:
                road = np.asarray([t.label in _ROAD_LABELS for t in tracks])[:, None]
                vehicle = np.asarray([parsed[i][3] in _ROAD_LABELS for i in detection_indices])
                mature = np.asarray([t.hits >= _VAN_MIN_HITS for t in tracks])[:, None]
                plausible |= road & vehicle & mature
                if self.live_divider:
                    plausible &= self._same_side(tracks, detection_indices, parsed)
            strong = plausible & recent & (predicted_iou >= _VAN_IOU) & (last_box_iou >= .50)
            overlap = np.maximum(predicted_iou, last_box_iou)
            contenders = motor & (overlap >= _HEAVY_AMBIGUITY_IOU)
            unique = strong & (contenders.sum(axis=1)[:, None] == 1)
            protected = unique.any(axis=0) & (contenders.sum(axis=0) == 1)
            eligible &= ~(protected & (overlap < .10))
        stale = confirmed & (ages[:, None] > self.stale_track_gate_after_seconds)
        x_limit = np.minimum(
            0.15,
            np.maximum(0.025, 1.25 * np.maximum(predicted[:, 2:3], measurements[None, :, 2])
                       + 0.005 * np.sqrt(ages[:, None])),
        )
        y_limit = np.minimum(
            0.15,
            np.maximum(0.025, 1.25 * np.maximum(predicted[:, 3:4], measurements[None, :, 3])
                       + 0.005 * np.sqrt(ages[:, None])),
        )
        stale_gate = (
            (predicted_iou > 0.0)
            & (np.abs(delta[..., 0]) <= x_limit)
            & (np.abs(delta[..., 1]) <= y_limit)
        )
        eligible &= ~stale | stale_gate

        distance_cost = np.minimum(mahalanobis / 16.0, 1.0)
        size_cost = np.minimum(np.abs(np.log(size_ratio)) / math.log(9.0), 1.0)
        overlap_score = np.maximum(predicted_iou, np.where(recent_overlap, last_box_iou, 0.0))
        pair_costs = 0.62 * distance_cost + 0.28 * (1.0 - overlap_score) + 0.10 * size_cost
        if self.dense_traffic:
            # Tentative motion has little history and covariance grows during
            # gaps. In a queue this can make a neighbouring motorist cheap to
            # claim. Gate on predicted displacement in box units and reserve
            # long-gap recovery for confirmed trajectories.
            motor = np.asarray([t.label in _MOTOR_LABELS for t in tracks])[:, None]
            scale = np.maximum(predicted[:, None, 2:4], measurements[None, :, 2:4])
            close = np.all(np.abs(delta) <= _DENSE_CENTER_LIMIT * scale, axis=2)
            recent = ages[:, None] <= _DENSE_TENTATIVE_SECONDS
            eligible &= ~motor | ((confirmed | recent) & close)
            # Prefer a recently observed vehicle in otherwise close matches.
            # Decay smoothly to avoid swapping IDs at a single time boundary.
            age_cost = np.clip((ages[:, None] - self.recent_overlap_seconds)
                               / self.stale_track_gate_after_seconds, 0., 1.)
            pair_costs += motor * _DENSE_GAP_PENALTY * age_cost
        costs[eligible] = pair_costs[eligible]
        return costs

    def _eviction_candidate(self, now: datetime) -> int | None:
        candidates = []
        for track in self._tracks.values():
            age = max(0.0, (now - track.last_seen_time).total_seconds())
            if age > 0:
                candidates.append((track.confirmed, -age, track.track_id))
        return min(candidates)[2] if candidates else None
