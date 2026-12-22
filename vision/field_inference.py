"""Bounded, ordered field inference. The live and recording workers keep their own policies."""

from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import math
from time import perf_counter

from vision.async_inference import OpenVinoRequests
from vision.field_coverage import EXTRA_HZ
from vision.field_dense import precision_slot, select as select_dense_crop
from vision.field_state import HZ, sample_boxes
from vision.live_uvh import _Cuda
from vision.live_uvh_child import MAX_FIELD_BATCH, MAX_FRAME_BYTES


class DeviceFailure(RuntimeError):
    """The shared process must be recreated. The current clip remains queued."""


def overlap_detections(predictions, telemetry, cancelled):
    """Prepare up to two ordered detector results while the caller tracks and scores.

    The first yield stays synchronous so a cold predictor can initialize on that
    frame. Afterward a single producer owns the mutable OpenVINO pipeline. Only
    detached results leave the producer. Close and drain before changing cameras.
    """
    depth = 2
    telemetry.update(detector_prefetch_depth=depth, detector_prefetch_frames=0,
                     detector_ready_frames=0, detector_wait_ms=0.0)
    with closing(predictions):
        first = next(predictions, None)
        if first is None:
            return
        yield first
        del first
        pending = deque()
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="field-detector") as pool:
            try:
                for _ in range(depth):
                    pending.append(pool.submit(next, predictions, None))
                while True:
                    job = pending.popleft()
                    ready = job.done()
                    began = perf_counter()
                    item = job.result()
                    if item is None:
                        return
                    telemetry["detector_wait_ms"] += 1000 * (perf_counter() - began)
                    telemetry["detector_prefetch_frames"] += 1
                    telemetry["detector_ready_frames"] += int(ready)
                    pending.append(pool.submit(next, predictions, None))
                    yield item
            finally:
                # The decoder may be blocked on a full queue or waiting for new
                # input when tracking fails. Stop admission before joining.
                cancelled.set()
                for job in pending:
                    job.cancel()
                for job in pending:
                    if not job.cancelled():
                        job.result()


class FieldCuda(_Cuda):
    # Only field startup may need this long on a cold recording drive.
    # Deadlines for predictions, cancellation and interactive UVH stay separate.
    startup_timeout = 540

    def predict_batch(self, frames):
        if not 1 <= len(frames) <= MAX_FIELD_BATCH:
            raise ValueError("Invalid field batch size")
        headers = []
        for f in frames:
            if len(f.pixels) != f.height * f.width * 3 or len(f.pixels) > MAX_FRAME_BYTES:
                raise ValueError("Unexpected field image size")
            headers.append([f.frame_id, f.height, f.width])
        self.deadline = perf_counter() + 5 + len(frames)
        writer = self.process.stdin
        writer.write(json.dumps(["field_batch", headers]).encode("ascii") + b"\n")
        for f in frames:
            writer.write(f.pixels)
        writer.flush()
        kind, rows = json.loads(self.process.stdout.readline(len(frames) * 128 * 1024))
        if kind != "field_batch" or len(rows) != len(frames):
            raise DeviceFailure("Incomplete UVH field batch response")
        for f, (sequence, detections) in zip(frames, rows, strict=True):
            if type(sequence) is not int or sequence != f.frame_id or not isinstance(detections, list):
                raise DeviceFailure("Stale UVH field batch response")
        self.deadline = math.inf
        return [detections for _, detections in rows]


def ordered_detections(source, detector, requests, telemetry):
    """Bootstrap a cold predictor once. Always drain each clip in frame order."""
    pipeline = None
    try:
        while True:
            start = perf_counter()
            item = next(source, None)
            telemetry["decode_wait_ms"] += (perf_counter() - start) * 1000
            if item is None:
                break
            if requests == 1:
                yield item, detector
                continue
            if pipeline is None:
                predictor = getattr(getattr(detector, "_model", None), "predictor", None)
                # A running field engine warms up before it accepts clips. Start
                # feeding the fresh per-clip request pool immediately in that case.
                warm = getattr(predictor, "done_warmup", False) is True
                if not warm:
                    yield item, detector
                pipeline = OpenVinoRequests(detector, requests, field_mode=True)
                if not warm:
                    continue
            if pipeline.full:
                prior = pipeline.submit(item, replace_oldest=True)
                prepared = pipeline.postprocess(prior)
                yield prepared.captured, prepared
            else:
                pipeline.submit(item)
        while pipeline is not None and pipeline.pending:
            prepared = pipeline.postprocess(pipeline.collect())
            yield prepared.captured, prepared
    finally:
        if pipeline is not None:
            pipeline.close()


class OrderedVotes:
    """Bounded staging scoped to a single sealed clip.

    Detection and motion tracking can run ahead. Apply passage observations, track endings
    and votes together in original order so no late vote can update a retired track.
    """

    def __init__(self, engine, result, telemetry, review):
        self.engine, self.result = engine, result
        self.telemetry = telemetry
        self.review = review
        self.bucket = result.state.last_bucket
        self.extra_bucket = result.state.votes.extra_bucket if result.state.coverage else None
        if self.extra_bucket is not None:
            self.telemetry["coverage_samples"] = 0
            result.state.votes.reset_metrics()
        if result.state.dense_recovery:
            self.telemetry["dense_crop_targets"] = 0
        if result.state.precision:
            self.telemetry.update(precision_gate_targets=0, precision_priority_targets=0)
        self.records, self.images = [], []
        self.pending = deque()
        # At most one GPU call and two pending preparation slots. Backpressure
        # halts this segment's decode instead of discarding any sampled frame.
        self.limit = 3 if engine.compact_prepare else 1

    def observe(self, captured, metadata, elapsed):
        bucket = elapsed * HZ // 1_000_000
        state = self.result.state
        extra = (state.coverage and bucket == self.bucket
                 and state.extra_due(metadata, elapsed, self.extra_bucket, drain=self.drain))
        boxes = sample_boxes(metadata, state.session) if self.review or bucket != self.bucket or extra else None
        candidates = None
        if extra and state.precision and boxes:
            # Prior votes, including vetoes, must be visible at the same media
            # timestamp regardless of asynchronous preparation or clip boundaries.
            self.drain()
            candidates, self.extra_bucket = precision_slot(boxes, state, elapsed, self.extra_bucket)
            extra = bool(candidates)
        selected = bool(boxes and (bucket != self.bucket or extra))
        crop = None
        if selected:
            image = captured.bgr
            if extra:
                self.extra_bucket = elapsed * EXTRA_HZ // 1_000_000
                self.telemetry["coverage_samples"] += 1
                if state.dense_recovery:
                    image, crop = select_dense_crop(image, boxes, state, candidates=candidates)
                    self.telemetry["dense_crop_targets"] += len(crop.targets)
                    if state.precision:
                        self.telemetry["precision_gate_targets"] += crop.gate_targets
                        self.telemetry["precision_priority_targets"] += crop.priority_targets
            else:
                self.bucket = bucket
            self.images.append((state.session, captured.frame_id, elapsed, boxes, image))
        elif boxes and self.review:
            self.review.consider(captured, metadata, elapsed, boxes)
        self.records.append((metadata, captured.timestamp, elapsed, selected, extra, crop))
        if len(self.images) == self.engine.batch_size or len(self.records) >= 64:
            self.submit()

    def submit(self):
        if self.records:
            if len(self.pending) == self.limit:
                self._oldest()
            job = self.engine.submit(self.images) if self.images else None
            self.pending.append((self.records, job))
            self.images, self.records = [], []

    def drain(self):
        while self.pending:
            self._oldest()
        if self.extra_bucket is not None:
            self.telemetry.update(self.result.state.votes.metrics)

    def _oldest(self):
        records, job = self.pending.popleft()
        replies = iter(self.engine.collect(job, self.telemetry)) if job else iter(())
        for metadata, timestamp, elapsed, selected, extra, crop in records:
            boxes = self.result.observe(metadata, timestamp, elapsed)
            if selected != bool(boxes):
                raise RuntimeError("UVH sampling schedule mismatch")
            if selected:
                frame, predictions = next(replies)
                if (
                    frame.epoch != self.result.state.session
                    or frame.frame_id != metadata["frame_id"]
                    or frame.elapsed_us != elapsed
                    or frame.objects != boxes
                ):
                    raise DeviceFailure("UVH vote belongs to another frame")
                try:
                    self.result.score(frame, predictions, extra=extra, crop=crop)
                except (ValueError, TypeError, KeyError, IndexError) as exc:
                    raise DeviceFailure("Malformed UVH vote evidence") from exc
        if next(replies, None) is not None:
            raise DeviceFailure("Excess UVH batch evidence")

    def close(self):
        # Flush every submitted transaction on a decode/validation exception.
        # A failed preparation must not leave later GPU jobs on another camera.
        error = None
        while self.pending:
            _, job = self.pending.popleft()
            if job is not None:
                try:
                    job.result()
                except Exception as exc:
                    if error is None:
                        error = exc
        if error is not None:
            raise error
