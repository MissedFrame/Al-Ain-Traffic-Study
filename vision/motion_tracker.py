"""Session-scoped, class-aware motion tracker for normalized detector boxes.

This module deliberately tracks detections only. It never emits a predicted box
as an observation, so downstream persistence only receives real model output.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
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


def _as_utc(value: datetime) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError("timestamp must be a datetime")
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _box_measurement(box: Iterable[Any]) -> tuple[np.ndarray, list[float]]:
    values = list(box)
    if len(values) != 4:
        raise ValueError("box must contain normalized xyxy coordinates")
    numeric = [float(value) for value in values]
    if not all(math.isfinite(value) for value in numeric):
        raise ValueError("box coordinates must be finite")
    x1, y1, x2, y2 = numeric
    if not (0 <= x1 <= x2 <= 1 and 0 <= y1 <= y2 <= 1):
        raise ValueError("box coordinates must be ordered and within [0, 1]")
    if x2 == x1 or y2 == y1:
        raise ValueError("box must have positive width and height")
    return np.array([(x1 + x2) / 2, (y1 + y2) / 2, x2 - x1, y2 - y1], dtype=np.float64), numeric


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
    a_min = a[..., :2] - a[..., 2:] / 2
    a_max = a[..., :2] + a[..., 2:] / 2
    b_min = b[..., :2] - b[..., 2:] / 2
    b_max = b[..., :2] + b[..., 2:] / 2
    intersection_size = np.maximum(0.0, np.minimum(a_max, b_max) - np.maximum(a_min, b_min))
    intersection = intersection_size[..., 0] * intersection_size[..., 1]
    area_a = np.maximum(0.0, a[..., 2]) * np.maximum(0.0, a[..., 3])
    area_b = np.maximum(0.0, b[..., 2]) * np.maximum(0.0, b[..., 3])
    union = area_a + area_b - intersection
    return np.divide(intersection, union, out=np.zeros_like(intersection), where=union > 0)


class MotionTracker:
    """Kalman motion prediction with class-gated global assignment.

    ``max_lost_seconds`` bounds confirmed-track reacquisition. Tentative tracks
    expire after 0.3 seconds; ``min_hits`` controls confirmation. IDs come from
    the caller's session-local generator and are never reused by this tracker.
    """

    algorithm = ALGORITHM

    def __init__(self, max_lost_seconds: float = 1.5, min_hits: int = 3,
                 min_confidence: float = 0.27, *, recovery_min_confidence: float | None = None,
                 confirmed_relative_center_limit: float | None = None, car_truck_continuity: bool = False):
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
        self.max_lost_seconds = float(max_lost_seconds)
        self.min_hits = int(min_hits)
        self.min_confidence = float(min_confidence)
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
                low_confidence.append(len(parsed))
            parsed.append((detection, measurement, box, label, confidence))

        self._last_frame_id = int(frame_id)
        self._last_timestamp = now

        expired: list[int] = []
        for track_id, track in list(self._tracks.items()):
            self._predict(track, now)
            age = max(0.0, (now - track.last_seen_time).total_seconds())
            lifetime = self.max_lost_seconds if track.confirmed else self.tentative_lost_seconds
            if age > lifetime:
                expired.append(track_id)
                del self._tracks[track_id]

        unmatched = set(range(len(parsed))) - set(low_confidence)
        observed: dict[int, tuple[dict[str, Any], list[float], float, int]] = {}

        def observe(track, detection_index):
            detection, measurement, box, _, confidence = parsed[detection_index]
            self._correct(track, measurement, now)
            if confidence >= self.min_confidence:
                track.last_primary_seen_time = now
            track.confidence = confidence
            track.box = box
            track.hits += 1
            track.confirmed = track.hits >= self.min_hits
            observed[track.track_id] = (detection, box, confidence, track.hits)

        # Confirmed tracks get first claim on detections. Tentative tracks may
        # not steal a detection from a temporarily occluded confirmed identity.
        for confirmed_phase in (True, False):
            tracks = [track for track in self._tracks.values() if track.confirmed is confirmed_phase]
            detection_indices = sorted(unmatched)
            matches = self._assign(tracks, detection_indices, parsed, now)
            for track, detection_index in matches:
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

        # Unmatched valid detections start tentative tracks. At capacity, evict
        # the stalest tentative/lost track first; if all slots are live confirmed
        # tracks, leave the new detection untracked rather than corrupt identity.
        occupied_boxes = {(item[0]["label"], *item[1]) for item in observed.values()}
        for detection_index in sorted(unmatched, key=lambda index: (-parsed[index][4], index)):
            detection, measurement, box, label, confidence = parsed[detection_index]
            # Only reject an otherwise unassigned, identical same-class
            # birth. Existing identities have already been assigned, including
            # two known people/vehicles whose boxes overlap during a crossing.
            # This never merges established IDs or invents observations.
            box_key = (label, *box)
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
            if self.car_truck_continuity:
                objects[-1]['detector_label'] = detection['label']
        return {
            "objects": objects,
            "ended_ids": sorted(set(expired)),
            # The caller should serialize this effective monotonic timestamp
            # with the frame so first_seen_at never appears to be in its future.
            "timestamp": now.isoformat().replace("+00:00", "Z"),
        }

    def _predict(self, track: _Track, now: datetime) -> None:
        dt = max(0.0, (now - track.state_time).total_seconds())
        # Bound a single numerical prediction step; track lifetime still uses
        # the true timestamp delta and expires before stale identities can persist.
        dt = min(dt, max(0.0, self.max_lost_seconds) + self.tentative_lost_seconds)
        transition = np.eye(8, dtype=np.float64)
        transition[:4, 4:] = np.eye(4) * dt
        process = np.zeros((8, 8), dtype=np.float64)
        for index, acceleration_variance in enumerate((0.45**2, 0.45**2, 0.12**2, 0.12**2)):
            p = index
            v = index + 4
            process[p, p] = acceleration_variance * dt**4 / 4
            process[p, v] = process[v, p] = acceleration_variance * dt**3 / 2
            process[v, v] = acceleration_variance * dt**2
        track.state = transition @ track.state
        track.state[2:4] = np.maximum(track.state[2:4], 1e-4)
        track.covariance = transition @ track.covariance @ transition.T + process
        track.state_time = now

    @staticmethod
    def _correct(track: _Track, measurement: np.ndarray, now: datetime) -> None:
        observation = np.zeros((4, 8), dtype=np.float64)
        observation[:, :4] = np.eye(4)
        noise = np.diag([0.012**2, 0.012**2, 0.02**2, 0.02**2])
        innovation = measurement - observation @ track.state
        innovation_covariance = observation @ track.covariance @ observation.T + noise
        gain = track.covariance @ observation.T @ np.linalg.inv(innovation_covariance)
        track.state = track.state + gain @ innovation
        identity = np.eye(8, dtype=np.float64)
        # Joseph form keeps the covariance symmetric/positive under roundoff.
        residual = identity - gain @ observation
        track.covariance = residual @ track.covariance @ residual.T + gain @ noise @ gain.T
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
        return self._unique_pairs(eligible, tracks, detection_indices)

    def _recover(self, tracks, detection_indices, parsed, observed, now):
        """Admit only a unique strong low-score observation for a confirmed track."""
        if not tracks:
            return []
        costs = self._pairwise_cost_matrix(tracks, detection_indices, parsed, now)
        predicted = np.asarray([track.state[:4] for track in tracks], dtype=np.float64)
        measured = np.asarray([parsed[index][1] for index in detection_indices], dtype=np.float64)
        iou = _pairwise_iou(predicted[:, None, :], measured[None, :, :])
        eligible = (costs < .9) & (iou >= _RECOVERY_IOU)
        if observed:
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
        covariances = np.asarray([
            track.covariance[:2, :2] + np.diag([0.012**2, 0.012**2])
            for track in tracks
        ], dtype=np.float64)
        inverses = np.asarray([np.linalg.pinv(covariance) for covariance in covariances])
        ages = np.asarray([
            max(0.0, (now - track.last_seen_time).total_seconds()) for track in tracks
        ], dtype=np.float64)
        last_boxes = np.asarray([_box_measurement(track.box)[0] for track in tracks], dtype=np.float64)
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

        confirmed = np.asarray([
            track.confirmed for track in tracks
        ], dtype=bool)[:, None]
        if self.confirmed_relative_center_limit is not None:
            scale = np.maximum(predicted[:, None, 2:4], measurements[None, :, 2:4])
            close = np.all(np.abs(delta) <= self.confirmed_relative_center_limit * scale, axis=2)
            eligible &= ~confirmed | close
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
        costs[eligible] = pair_costs[eligible]
        return costs

    def _eviction_candidate(self, now: datetime) -> int | None:
        candidates = []
        for track in self._tracks.values():
            age = max(0.0, (now - track.last_seen_time).total_seconds())
            if age > 0:
                candidates.append((track.confirmed, -age, track.track_id))
        return min(candidates)[2] if candidates else None
