"""Process-local CPU detection cache for historical replay only. Never cache tracking state."""

from collections import OrderedDict, deque
from contextlib import contextmanager, redirect_stdout
from hashlib import sha256
import sys
from time import perf_counter
from types import SimpleNamespace
from typing import NamedTuple

from vision.async_inference import OpenVinoRequests, PreparedDetections


class Detection(NamedTuple):
    label: str
    conf: float
    x: float
    y: float
    w: float
    h: float


def image_key(model, image):
    # The decoder can return a strided array. Hash actual pixels without row padding.
    pixels = memoryview(image)
    return (model, pixels.shape, pixels.format,
            sha256(pixels if pixels.c_contiguous else pixels.tobytes()).digest())


class FrameCache:
    def __init__(self, max_frames=48000, max_boxes=1_000_000):
        self.items = OrderedDict()
        self.max_frames, self.max_boxes = max_frames, max_boxes
        self.hits = self.misses = self.boxes = 0

    def save(self, key, result):
        # Retain only the exact numeric values consumed by worker.analyze_metadata.
        boxes = tuple(Detection(b.label, float(b.conf), float(b.x), float(b.y), float(b.w), float(b.h))
                      for b in result.detections)
        self.boxes -= len(self.items.pop(key, ()))
        self.items[key] = boxes
        self.boxes += len(boxes)
        while self.boxes > self.max_boxes or len(self.items) > self.max_frames:
            self.boxes -= len(self.items.popitem(last=False)[1])
        return boxes

    def ordered(self, source, detector, requests, telemetry, *, model):
        """Retain request concurrency for cache misses and retire every frame in order."""
        pending = deque()
        pipeline = None

        def retire():
            captured, key, boxes = pending.popleft()
            if boxes is None:
                prepared = pipeline.postprocess(pipeline.collect())
                if prepared.captured is not captured:
                    raise RuntimeError("Out-of-order detector result")
                boxes = self.save(key, prepared.detected)
            ready = SimpleNamespace(detections=boxes)
            return captured, PreparedDetections(captured, ready, {}, perf_counter(), 0.)

        try:
            for frame in source:
                key = image_key(model, frame.bgr)
                boxes = self.items.get(key)
                if boxes is not None:
                    self.hits += 1
                    self.items.move_to_end(key)
                else:
                    self.misses += 1
                    if pipeline is None:
                        # The pinned OTVision predictor bootstraps with the first real image.
                        with redirect_stdout(sys.stderr):
                            output = detector._predict(dict(
                                data=frame.bgr, frame=frame.frame_id, source="live-or-file-worker-input",
                                output="", occurrence=frame.timestamp,
                            ))
                        boxes = self.save(key, output)
                        if requests > 1:
                            pipeline = OpenVinoRequests(detector, requests, field_mode=True)
                    else:
                        if pipeline.full:
                            yield retire()
                        pipeline.submit(frame)
                pending.append((frame, key, boxes))
                # A streak of hits behind a slow miss must never retain an entire recording.
                while pending and (pending[0][2] is not None or len(pending) >= 2 * requests):
                    yield retire()
            while pending:
                yield retire()
        finally:
            if pipeline is not None:
                pipeline.close()

    @contextmanager
    def stream(self, worker, model):
        """Bind only around one local replay in this single-owner CLI process.

        Keep the worker's decoding, clocks, tracker, geometry encoder and evidence builder
        untouched. The two VisDrone profiles have a different pipeline and bypass this hook.
        """
        from functools import partial

        previous = worker.ordered_detections
        worker.ordered_detections = partial(self.ordered, model=model)
        try:
            yield
        finally:
            worker.ordered_detections = previous
