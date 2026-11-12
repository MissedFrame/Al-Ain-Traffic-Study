"""Optional accuracy-first tiled inference adapter for the OTVision detector.

The wrapped detector remains the sole model/runtime. This module adds four
bounded, overlapping crops around the existing full-frame pass, maps all boxes
back to source-frame pixels, and removes only high-overlap cross-pass repeats.
It does not infer unseen objects or change class labels.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import math
from typing import Any

from OTVision.domain.detection import Detection


VEHICLE_CLASSES = frozenset({"car", "motorcycle", "bus", "truck"})


@dataclass(frozen=True)
class RefinementConfig:
    tile_fraction: float = 0.55
    min_frame_side: int = 256
    same_class_duplicate_iou: float = 0.82
    cross_vehicle_duplicate_iou: float = 0.93
    cross_vehicle_max_area_ratio: float = 1.6

    def __post_init__(self) -> None:
        if not 0.5 <= self.tile_fraction < 1.0:
            raise ValueError("tile_fraction must be in [0.5, 1)")
        if self.min_frame_side < 1:
            raise ValueError("min_frame_side must be positive")
        if not 0 <= self.same_class_duplicate_iou <= 1:
            raise ValueError("same_class_duplicate_iou must be in [0, 1]")
        if not 0 <= self.cross_vehicle_duplicate_iou <= 1:
            raise ValueError("cross_vehicle_duplicate_iou must be in [0, 1]")
        if not math.isfinite(self.cross_vehicle_max_area_ratio) or self.cross_vehicle_max_area_ratio < 1:
            raise ValueError("cross_vehicle_max_area_ratio must be finite and at least one")


DEFAULT_CONFIG = RefinementConfig()


def get_profile_settings(config: RefinementConfig | None = None) -> dict[str, Any]:
    """Return serializable accuracy-profile settings for API provenance."""
    cfg = config or DEFAULT_CONFIG
    overlap_fraction = max(0.0, (2 * cfg.tile_fraction - 1) / cfg.tile_fraction)
    return {
        "profile": "accuracy_tiled_v1",
        "base_profile": "standard",
        "base_inference_passes": 1,
        "tile_count": 4,
        "max_passes_per_frame": 5,
        "tile_fraction_per_axis": cfg.tile_fraction,
        "overlap_fraction_within_tile": round(overlap_fraction, 6),
        "min_frame_side_for_tiling": cfg.min_frame_side,
        "input_size": 640,
        "precision": "FP32",
        "confidence_threshold": 0.25,
        "nms_iou": 0.45,
        "same_class_cross_pass_iou": cfg.same_class_duplicate_iou,
        "cross_vehicle_class_iou": cfg.cross_vehicle_duplicate_iou,
        "cross_vehicle_max_area_ratio": cfg.cross_vehicle_max_area_ratio,
        "deduplication_scope": "cross-pass only; no within-pass suppression",
        "class_policy": "preserve model label; no shape-based relabeling",
        "prediction_policy": "observed detections only; no predicted boxes",
    }


def tile_windows(width: int, height: int, config: RefinementConfig | None = None) -> list[tuple[int, int, int, int]]:
    """Return four stable overlapping xyxy crops, or no crops for small frames."""
    cfg = config or DEFAULT_CONFIG
    if width < cfg.min_frame_side or height < cfg.min_frame_side:
        return []
    # Round to nearest integer to avoid floating-point artifacts such as
    # ceil(720 * .55) becoming 397 for an intended 396-pixel crop.
    tile_width = min(width, max(1, int(round(width * cfg.tile_fraction))))
    tile_height = min(height, max(1, int(round(height * cfg.tile_fraction))))
    x_starts = (0, width - tile_width)
    y_starts = (0, height - tile_height)
    return [
        (x, y, x + tile_width, y + tile_height)
        for y in y_starts
        for x in x_starts
    ]


def _xyxy(detection: Detection) -> tuple[float, float, float, float]:
    return (float(detection.x), float(detection.y),
            float(detection.x + detection.w), float(detection.y + detection.h))


def _iou(left: Detection, right: Detection) -> float:
    lx1, ly1, lx2, ly2 = _xyxy(left)
    rx1, ry1, rx2, ry2 = _xyxy(right)
    width = max(0.0, min(lx2, rx2) - max(lx1, rx1))
    height = max(0.0, min(ly2, ry2) - max(ly1, ry1))
    intersection = width * height
    union = max(0.0, left.w) * max(0.0, left.h) + max(0.0, right.w) * max(0.0, right.h) - intersection
    return intersection / union if union > 0 else 0.0


@dataclass
class _Candidate:
    pass_index: int
    detection: Detection


@dataclass
class _Cluster:
    anchor: Detection
    winner: Detection
    pass_indices: set[int]


def merge_cross_pass_detections(
    passes: list[list[Detection]],
    config: RefinementConfig | None = None,
) -> list[Detection]:
    """Merge only strong cross-pass repeats; preserve all within-pass boxes."""
    cfg = config or DEFAULT_CONFIG
    candidates = [
        _Candidate(pass_index, detection)
        for pass_index, detections in enumerate(passes)
        for detection in detections
        if detection.w > 0 and detection.h > 0 and math.isfinite(float(detection.conf))
    ]
    candidates.sort(key=lambda item: (
        item.pass_index,
        -float(item.detection.conf),
        str(item.detection.label).lower(),
        float(item.detection.x),
        float(item.detection.y),
    ))
    clusters: list[_Cluster] = []
    for candidate in candidates:
        detection = candidate.detection
        label = detection.label.lower()
        match: tuple[float, _Cluster] | None = None
        for cluster in clusters:
            if candidate.pass_index in cluster.pass_indices:
                continue
            anchor_label = cluster.anchor.label.lower()
            if label == anchor_label:
                threshold = cfg.same_class_duplicate_iou
            elif label in VEHICLE_CLASSES and anchor_label in VEHICLE_CLASSES:
                left_area = max(float(detection.w) * float(detection.h), 1e-9)
                right_area = max(float(cluster.anchor.w) * float(cluster.anchor.h), 1e-9)
                area_ratio = max(left_area, right_area) / min(left_area, right_area)
                if area_ratio > cfg.cross_vehicle_max_area_ratio:
                    continue
                threshold = cfg.cross_vehicle_duplicate_iou
            else:
                continue
            overlap = _iou(detection, cluster.anchor)
            if overlap >= threshold and (match is None or overlap > match[0]):
                match = (overlap, cluster)
        if match is None:
            clusters.append(_Cluster(detection, detection, {candidate.pass_index}))
            continue
        cluster = match[1]
        cluster.pass_indices.add(candidate.pass_index)
        # Preserve the first (full-frame, when present) prediction exactly.
        # Crops may add detections, but a crop's higher score or class must not
        # replace a baseline box and silently worsen its localization/label.
    return [cluster.winner for cluster in clusters]


class AccuracyProfileDetector:
    """Wrap an existing OTVision detector with full-frame plus tiled inference.

    The wrapped detector must return OTVision `Detection` objects in pixel xywh
    coordinates (or have `config.normalized=True`, which this adapter converts).
    The wrapper delegates all other attributes so existing model/runtime setup is
    unchanged.
    """

    def __init__(self, detector: Any, config: RefinementConfig | None = None):
        self._detector = detector
        self._config = config or DEFAULT_CONFIG

    def __getattr__(self, name: str) -> Any:
        return getattr(self._detector, name)

    def get_profile_settings(self) -> dict[str, Any]:
        return get_profile_settings(self._config)

    def _predict(self, frame: dict[str, Any]) -> Any:
        full_frame = self._detector._predict(frame)
        image = frame.get("data")
        if image is None:
            return full_frame
        height, width = image.shape[:2]
        windows = tile_windows(width, height, self._config)
        if not windows:
            return full_frame

        detector_config = getattr(self._detector, "config", None)
        yolo_config = getattr(detector_config, "yolo_config", None)
        normalized = bool(getattr(detector_config, "normalized", getattr(yolo_config, "normalized", False)))
        pass_detections: list[list[Detection]] = [
            self._map_detections(full_frame.detections, width, height, 0, 0, width, height, normalized)
        ]
        for x1, y1, x2, y2 in windows:
            crop = image[y1:y2, x1:x2]
            crop_frame = {**frame, "data": crop}
            result = self._detector._predict(crop_frame)
            pass_detections.append(
                self._map_detections(result.detections, x2 - x1, y2 - y1, x1, y1, width, height, normalized)
            )
        merged = merge_cross_pass_detections(pass_detections, self._config)
        return replace(full_frame, detections=merged)

    @staticmethod
    def _map_detections(
        detections: Any,
        source_width: int,
        source_height: int,
        offset_x: int,
        offset_y: int,
        frame_width: int,
        frame_height: int,
        normalized: bool,
    ) -> list[Detection]:
        mapped: list[Detection] = []
        for detection in detections:
            raw_values = (detection.x, detection.y, detection.w, detection.h, detection.conf)
            if not all(math.isfinite(float(value)) for value in raw_values):
                continue
            scale_x = source_width if normalized else 1.0
            scale_y = source_height if normalized else 1.0
            left = max(0.0, min(float(frame_width), float(detection.x) * scale_x + offset_x))
            top = max(0.0, min(float(frame_height), float(detection.y) * scale_y + offset_y))
            right = max(0.0, min(float(frame_width), float(detection.x + detection.w) * scale_x + offset_x))
            bottom = max(0.0, min(float(frame_height), float(detection.y + detection.h) * scale_y + offset_y))
            confidence = float(detection.conf)
            if (not all(math.isfinite(value) for value in (left, top, right, bottom, confidence))
                    or right <= left or bottom <= top):
                continue
            mapped.append(Detection(
                label=str(detection.label),
                conf=confidence,
                x=left,
                y=top,
                w=right - left,
                h=bottom - top,
            ))
        return mapped
