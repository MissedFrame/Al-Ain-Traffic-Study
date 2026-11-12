"""Build a structurally frozen, synthetic 4-class x 3-split video dataset."""
from __future__ import annotations

import json
from pathlib import Path

from dataset_tools.annotation import inspect_annotations
from dataset_tools.annotation_cli import approve_export
from dataset_tools.lifecycle import freeze_dataset
from dataset_tools.tests import sha256_bytes, write_jsonl
from dataset_tools.tests.test_annotation import AnnotationFixture


def make_video_fixture(root: Path, *, freeze: bool = True):
    """Create twelve tiny unique videos and explicit fabricated review records.

    All bytes stay under the caller's isolated temporary root. These clips
    contain colored rectangles, not traffic, and cannot measure model quality.
    """
    import cv2
    import numpy as np

    fixture = AnnotationFixture(root)
    fixture.make_project_coverage()
    for index, asset in enumerate(fixture.p1.assets, start=1):
        old_path = root / asset['relative_path']
        relative = f'media/synthetic-{index:03d}.avi'
        path = root / relative
        writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*'MJPG'), 10.0, (96, 64))
        if not writer.isOpened():
            raise RuntimeError('Synthetic MJPG writer unavailable in the pinned CPU environment')
        try:
            for frame_id in range(4):
                frame = np.zeros((64, 96, 3), dtype=np.uint8)
                frame[:] = (index * 11 % 255, index * 17 % 255, index * 23 % 255)
                # The index-specific line ensures different encoded bytes even
                # for matching class/split combinations; source duplicates
                # across splits are deliberately not introduced.
                frame[4:60, 4:92] = ((index * 29 + frame_id) % 255, 90, 180)
                frame[8:12, 8:8 + index] = (255, 255, 255)
                writer.write(frame)
        finally:
            writer.release()
        asset.update(relative_path=relative, sha256=sha256_bytes(path.read_bytes()),
                     width=96, height=64, fps=10.0)
        old_path.unlink()
    for task in fixture.xml.findall('meta/project/tasks/task'):
        task.find('size').text = '4'
        task.find('stop_frame').text = '3'
        task.find('original_size/width').text = '96'
        task.find('original_size/height').text = '64'
    for track in fixture.xml.findall('track'):
        for box, frame_id in zip(track.findall('box'), (0, 3), strict=True):
            box.set('frame', str(frame_id))
            box.set('xtl', '4'); box.set('ytl', '4')
            box.set('xbr', '92'); box.set('ybr', '60')
    fixture.write()
    inspected = inspect_annotations(root, require_reviewed=True)
    if not inspected['valid']:
        raise AssertionError(inspected)
    write_jsonl(root / 'exports/track_crops.jsonl', inspected['rows'])
    (root / 'validation').mkdir(exist_ok=True)
    approved = approve_export(root, reviewed_by='SYNTHETIC TEST FIXTURE ONLY',
        reviewed_at='2026-11-07T12:00:00Z', confirm_human_review=True)
    if not approved['valid']:
        raise AssertionError(approved)
    if freeze:
        frozen = freeze_dataset(root)
        if not frozen['valid'] or not frozen['ready_for_training']:
            raise AssertionError(frozen)
    return fixture


def snapshot_files(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes()
            for path in root.rglob('*') if path.is_file()}
