"""Deterministic whole-vehicle preprocessing and bounded private-frame reuse."""
from __future__ import annotations

from collections import OrderedDict, defaultdict
from dataclasses import asdict, dataclass
import hashlib
import math
import os
from pathlib import Path

import cv2
import numpy as np
import torch

from dataset_tools.paths import safe_file
from dataset_tools.validation import file_sha256
from . import CLASS_ORDER


@dataclass(frozen=True)
class Preprocessing:
    input_size: int = 224
    margin: float = 0.05
    pad_value: int = 114
    frame_cache_bytes: int = 64 * 1024 * 1024

    def __post_init__(self):
        if type(self.input_size) is not int or not 64 <= self.input_size <= 512 or self.input_size % 32:
            raise ValueError('Input size must be a multiple of 32 between 64 and 512')
        if type(self.margin) not in {int, float} or not math.isfinite(self.margin) or not 0 <= self.margin <= 0.25:
            raise ValueError('Margin must be finite in [0,0.25]')
        if type(self.pad_value) is not int or not 0 <= self.pad_value <= 255:
            raise ValueError('Padding value must be an integer in [0,255]')
        if type(self.frame_cache_bytes) is not int or not 0 <= self.frame_cache_bytes <= 256 * 1024 * 1024:
            raise ValueError('Frame cache must be bounded to 0–256 MiB')

    def manifest(self) -> dict:
        return {**asdict(self), 'version': 1, 'color_input': 'BGR', 'color_model': 'RGB',
                'layout': 'CHW', 'dtype': 'float32', 'value_scale': 'divide_by_255',
                'normalization_mean': [0, 0, 0], 'normalization_std': [1, 1, 1],
                'resize': 'aspect_preserving_centered_letterbox', 'interpolation': 'opencv_INTER_LINEAR',
                'bbox_rounding': 'floor_min_ceil_max_after_margin_and_clip',
                'augmentation': 'none', 'center_crop': False}


def preprocess_bgr(frame: np.ndarray, bbox, config: Preprocessing) -> torch.Tensor:
    if not isinstance(config, Preprocessing):
        raise TypeError('Expected explicit preprocessing configuration')
    if not isinstance(frame, np.ndarray) or frame.dtype != np.uint8 or frame.ndim != 3 or frame.shape[2] != 3:
        raise ValueError('Source must be an original uint8 BGR frame')
    height, width = frame.shape[:2]
    if width < 1 or height < 1 or width * height > 16_000_000:
        raise ValueError('Source dimensions are invalid or exceed the 16-megapixel decode limit')
    if not isinstance(bbox, (list, tuple)) or len(bbox) != 4 or any(
            type(value) not in {int, float} or not math.isfinite(value) for value in bbox):
        raise ValueError('Bounding box must contain four finite numeric coordinates')
    x1, y1, x2, y2 = bbox
    if not 0 <= x1 < x2 <= width or not 0 <= y1 < y2 <= height:
        raise ValueError('Vehicle box must be ordered and within the original frame')
    mx, my = (x2 - x1) * config.margin, (y2 - y1) * config.margin
    left, top = max(0, math.floor(x1 - mx)), max(0, math.floor(y1 - my))
    right, bottom = min(width, math.ceil(x2 + mx)), min(height, math.ceil(y2 + my))
    crop = frame[top:bottom, left:right]
    scale = min(config.input_size / crop.shape[1], config.input_size / crop.shape[0])
    target_width = min(config.input_size, max(1, round(crop.shape[1] * scale)))
    target_height = min(config.input_size, max(1, round(crop.shape[0] * scale)))
    resized = cv2.resize(crop, (target_width, target_height), interpolation=cv2.INTER_LINEAR)
    canvas = np.full((config.input_size, config.input_size, 3), config.pad_value, dtype=np.uint8)
    dx, dy = (config.input_size - target_width) // 2, (config.input_size - target_height) // 2
    canvas[dy:dy + target_height, dx:dx + target_width] = resized
    rgb = cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB)
    tensor = torch.from_numpy(np.ascontiguousarray(rgb.transpose(2, 0, 1))).to(dtype=torch.float32)
    return tensor.div_(255.0)


def _identity(path: Path):
    value = path.stat()
    return value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns


class GroupCropDataset:
    """One train view per group/epoch; fixed bounded validation views per group.

    No final-test split is accepted. Cache entries are original frames in RAM,
    never persisted crops; returned tensors are freshly owned by each caller.
    """

    def __init__(self, root: Path, rows: list[dict], assets: dict[str, dict],
                 config: Preprocessing, *, training: bool, seed: int = 42, max_views: int = 3,
                 activity_guard=None):
        if type(training) is not bool or type(seed) is not int or not 0 <= seed < 2**32:
            raise ValueError('Training mode and seed must be explicit and bounded')
        if type(max_views) is not int or not 1 <= max_views <= 5:
            raise ValueError('Use one to five separated views per physical group')
        self.root, self.assets, self.config = Path(root), assets, config
        self.training, self.seed, self.epoch = training, seed, 0
        self._activity_guard = activity_guard
        self._cache = OrderedDict()
        self._verified_sources = {}
        self.stats = {'cache_hits': 0, 'decodes': 0, 'cache_bytes': 0, 'peak_cache_bytes': 0,
                      'source_hash_checks': 0, 'cache_misses': 0}
        grouped = defaultdict(list)
        expected_split = 'train' if training else 'validation'
        for row in rows:
            if row.get('split') != expected_split:
                raise ValueError('Only train or validation rows may enter this loader; final test stays sealed')
            if row.get('study_class') not in CLASS_ORDER or row.get('human_label_status') not in {'reviewed', 'adjudicated'}:
                raise ValueError('Only resolved reviewed four-class labels can train or tune a classifier')
            if row.get('visibility') != 'clear' or row.get('truncation') != 'none':
                raise ValueError('First pilot requires clear whole-vehicle views')
            if row.get('ambiguity_reason') not in {None, 'generic_label_mismatch'}:
                raise ValueError('Unresolved ambiguity cannot enter hard-label training')
            if row.get('media_asset_id') not in assets:
                raise ValueError('Crop source asset is missing')
            grouped[row['physical_vehicle_group_id']].append(dict(row))
        if not grouped or len(grouped) > 100_000:
            raise ValueError('Dataset needs a bounded nonempty set of physical groups')
        self.group_ids = tuple(sorted(grouped))
        self.group_labels = {}
        self.group_metadata = {}
        self.rows = []
        self._by_group = {}
        for group in self.group_ids:
            candidates = sorted(grouped[group], key=lambda row: (row['media_asset_id'], row['frame_id'], row['cvat_task_id'], row['cvat_track_id']))
            if len({row['study_class'] for row in candidates}) != 1:
                raise ValueError('A physical group cannot carry contradictory hard classes')
            self.group_labels[group] = CLASS_ORDER.index(candidates[0]['study_class'])
            unique = {}
            for row in candidates:
                key = row['media_asset_id'], row['frame_id']
                if key in unique and row['bbox_xyxy_pixels'] != unique[key]['bbox_xyxy_pixels']:
                    raise ValueError('Overlapping track fragments disagree on the physical vehicle box')
                unique.setdefault(key, row)
            candidates = list(unique.values())
            count = min(max_views, len(candidates))
            indices = [0] if count == 1 else [round(i * (len(candidates) - 1) / (count - 1)) for i in range(count)]
            views = [candidates[index] for index in indices]
            self._by_group[group] = views
            self.rows.extend(views)
            self.group_metadata[group] = {key: (next(iter(values)) if len(values) == 1 else 'mixed')
                for key in ('site_id', 'capture_session_id', 'visibility', 'truncation')
                for values in [{str(row[key]) for row in candidates}]}
        self._items = self.group_ids if training else tuple(self.rows)

    def __len__(self):
        return len(self._items)

    def set_epoch(self, epoch: int):
        if type(epoch) is not int or epoch < 0:
            raise ValueError('Epoch must be a nonnegative integer')
        self.epoch = epoch

    def _read_frame(self, row: dict) -> np.ndarray:
        asset = self.assets[row['media_asset_id']]
        path = safe_file(self.root, asset['relative_path'])
        current = _identity(path)
        previous = self._verified_sources.get(row['media_asset_id'])
        if previous is not None and previous != current:
            raise ValueError('Source changed after initial verification')
        if previous is None:
            if file_sha256(path) != asset['sha256']:
                raise ValueError('Source hash differs from the frozen manifest')
            self._verified_sources[row['media_asset_id']] = current
            self.stats['source_hash_checks'] += 1
        key = row['media_asset_id'], row['frame_id']
        if key in self._cache:
            self.stats['cache_hits'] += 1
            self._cache.move_to_end(key)
            return self._cache[key]
        self.stats['cache_misses'] += 1
        capture = cv2.VideoCapture(str(path))
        try:
            if not capture.isOpened():
                raise ValueError('Cannot decode the original source video')
            if asset['width'] * asset['height'] > 16_000_000:
                raise ValueError('Source exceeds the 16-megapixel decode limit')
            if (round(capture.get(cv2.CAP_PROP_FRAME_WIDTH)), round(capture.get(cv2.CAP_PROP_FRAME_HEIGHT))) != (asset['width'], asset['height']):
                raise ValueError('Decoded source dimensions differ from the source manifest')
            actual_fps = capture.get(cv2.CAP_PROP_FPS)
            if not math.isfinite(actual_fps) or not math.isclose(actual_fps, asset['fps'], rel_tol=0.001):
                raise ValueError('Decoded source FPS differs from the declared nominal rate')
            frame_id = row['frame_id']
            if type(frame_id) is not int or not 0 <= frame_id < capture.get(cv2.CAP_PROP_FRAME_COUNT):
                raise ValueError('Crop frame is outside the actual source frame range')
            if frame_id and not capture.set(cv2.CAP_PROP_POS_FRAMES, frame_id):
                raise ValueError('Source decoder cannot seek to the required frame')
            if abs(capture.get(cv2.CAP_PROP_POS_FRAMES) - frame_id) > 0.1:
                raise ValueError('Source decoder frame indexing disagrees with the crop recipe')
            ok, frame = capture.read()
            if not ok or frame is None or frame.shape != (asset['height'], asset['width'], 3):
                raise ValueError('Cannot decode the expected original frame')
        finally:
            capture.release()
        if _identity(path) != current:
            raise ValueError('Source changed during decoding')
        self.stats['decodes'] += 1
        if frame.nbytes <= self.config.frame_cache_bytes:
            while self._cache and self.stats['cache_bytes'] + frame.nbytes > self.config.frame_cache_bytes:
                _, removed = self._cache.popitem(last=False)
                self.stats['cache_bytes'] -= removed.nbytes
            self._cache[key] = frame
            self.stats['cache_bytes'] += frame.nbytes
            self.stats['peak_cache_bytes'] = max(self.stats['peak_cache_bytes'], self.stats['cache_bytes'])
        return frame

    def __getitem__(self, index: int):
        if self._activity_guard is not None:
            self._activity_guard()
        if self.training:
            group = self.group_ids[index]
            options = self._by_group[group]
            offset = int.from_bytes(hashlib.sha256(f'{self.seed}:{group}'.encode()).digest()[:8], 'big')
            row = options[(offset + self.epoch) % len(options)]
        else:
            row = self.rows[index]
            group = row['physical_vehicle_group_id']
        tensor = preprocess_bgr(self._read_frame(row), row['bbox_xyxy_pixels'], self.config)
        return tensor, CLASS_ORDER.index(row['study_class']), group

    def close(self):
        self._cache.clear()
        self.stats['cache_bytes'] = 0
