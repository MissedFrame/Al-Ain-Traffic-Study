"""Owned original-pixel crops and torch-free P3-equivalent preprocessing.

Quality thresholds are provisional operational guards, not validated measures of
vehicle visibility, taxonomy, or classifier accuracy. No decoded frame is kept.
"""
from __future__ import annotations

from dataclasses import dataclass
import math

import cv2
import numpy as np


@dataclass(frozen=True)
class CropConfig:
    input_size: int = 224
    margin: float = 0.05
    pad_value: int = 114
    min_dimension: int = 32
    min_area: int = 1024
    min_laplacian_variance: float = 20.0
    reject_boundary: bool = True

    def __post_init__(self):
        if type(self.input_size) is not int or not 64 <= self.input_size <= 512 or self.input_size % 32:
            raise ValueError('Input size must be a multiple of 32 in [64,512]')
        if type(self.margin) not in (int, float) or not math.isfinite(self.margin) or not 0 <= self.margin <= .25:
            raise ValueError('Margin must be finite in [0,.25]')
        if type(self.pad_value) is not int or not 0 <= self.pad_value <= 255:
            raise ValueError('Invalid padding value')
        if any(type(value) is not int or value < 1 for value in (self.min_dimension, self.min_area)):
            raise ValueError('Quality dimensions must be positive integers')
        if (type(self.min_laplacian_variance) not in (int, float)
                or not math.isfinite(self.min_laplacian_variance) or self.min_laplacian_variance < 0):
            raise ValueError('Invalid sharpness threshold')
        if type(self.reject_boundary) is not bool:
            raise ValueError('Boundary policy must be explicit')

    @property
    def workspace_bytes(self):
        # Reserve for resize, canvas, RGB, contiguous CHW and FP32 conversion,
        # including conservative room for quality grayscale/Laplacian scratch.
        return 24 * self.input_size * self.input_size


@dataclass(frozen=True)
class CropQuality:
    accepted: bool
    reason: str
    score: float
    source_box: tuple[float, float, float, float]
    crop_box: tuple[int, int, int, int]
    boundary_touching: bool
    laplacian_variance: float


def _validate_frame(frame):
    if (not isinstance(frame, np.ndarray) or frame.dtype != np.uint8
            or frame.ndim != 3 or frame.shape[2] != 3
            or min(frame.shape[:2]) < 1 or frame.shape[0] * frame.shape[1] > 16_000_000):
        raise ValueError('Expected an original uint8 BGR frame of at most 16 megapixels')


def owned_crop_bgr(frame, bbox, config: CropConfig = CropConfig(), *, max_bytes=32 * 1024 * 1024):
    """Return ``(owned_readonly_crop_or_None, quality)`` after bounded copy.

    The current observed vehicle box must be entirely in the source. Padding
    alone clips at the border, matching P3. Boundary-touching observations may
    be rejected by the provisional quality guard. Rejected crops retain no
    pixels. The caller transfers an accepted array exclusively to the worker.
    """
    _validate_frame(frame)
    if not isinstance(config, CropConfig):
        raise TypeError('Explicit CropConfig required')
    if type(max_bytes) is not int or max_bytes < 1:
        raise ValueError('Crop byte budget must be positive')
    if not isinstance(bbox, (list, tuple)) or len(bbox) != 4 or any(
            type(v) not in (int, float) or not math.isfinite(v) for v in bbox):
        raise ValueError('Box must contain four finite coordinates')
    h, w = frame.shape[:2]
    x1, y1, x2, y2 = bbox
    if not 0 <= x1 < x2 <= w or not 0 <= y1 < y2 <= h:
        raise ValueError('Box must be ordered and inside original frame')
    mx, my = (x2 - x1) * config.margin, (y2 - y1) * config.margin
    bounds = (max(0, math.floor(x1 - mx)), max(0, math.floor(y1 - my)),
              min(w, math.ceil(x2 + mx)), min(h, math.ceil(y2 + my)))
    left, top, right, bottom = bounds
    boundary = x1 <= 0 or y1 <= 0 or x2 >= w or y2 >= h
    reason = None
    if (x2 - x1) < config.min_dimension or (y2 - y1) < config.min_dimension or (x2-x1)*(y2-y1) < config.min_area:
        reason = 'crop_too_small'
    elif config.reject_boundary and boundary:
        reason = 'boundary_touching'
    elif (right-left)*(bottom-top)*3 > max_bytes:
        reason = 'crop_byte_budget'
    if reason:
        return None, CropQuality(False, reason, 0., tuple(bbox), bounds, boundary, 0.)
    # Quality is measured on bounded resize: avoid frame-sized float64 scratch.
    source = frame[top:bottom, left:right]
    scale = min(1., config.input_size / max(source.shape[:2]))
    small = cv2.resize(source, (max(1, round(source.shape[1]*scale)),
                                max(1, round(source.shape[0]*scale))), interpolation=cv2.INTER_LINEAR)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    sharpness = float(cv2.Laplacian(gray, cv2.CV_32F).var())
    if sharpness < config.min_laplacian_variance:
        return None, CropQuality(False, 'blur_provisional', sharpness, tuple(bbox), bounds, boundary, sharpness)
    crop = source.copy(order='C')
    crop.flags.writeable = False
    return crop, CropQuality(True, 'quality_pass_provisional', sharpness, tuple(bbox), bounds, boundary, sharpness)


def preprocess_crop_bgr(crop, config: CropConfig = CropConfig()):
    """P3 letterbox/color/FP32 recipe on an already margin-expanded crop.

    Returns contiguous CHW float32; no second crop or second margin is applied.
    """
    _validate_frame(crop)
    if not isinstance(config, CropConfig):
        raise TypeError('Explicit CropConfig required')
    size = config.input_size
    scale = min(size / crop.shape[1], size / crop.shape[0])
    tw, th = min(size, max(1, round(crop.shape[1]*scale))), min(size, max(1, round(crop.shape[0]*scale)))
    resized = cv2.resize(crop, (tw, th), interpolation=cv2.INTER_LINEAR)
    canvas = np.full((size, size, 3), config.pad_value, dtype=np.uint8)
    dx, dy = (size-tw)//2, (size-th)//2
    canvas[dy:dy+th, dx:dx+tw] = resized
    rgb = cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB)
    tensor = np.ascontiguousarray(rgb.transpose(2, 0, 1), dtype=np.float32)
    tensor /= np.float32(255.)
    return tensor
