"""One-frame CPU lookahead for offline CUDA recordings and their comparison.

The caller owns the reader and runs the original detector, NMS and tracker on
the calling thread. The producer calls only the pinned CPU image transform.
"""
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import contextmanager
from copy import copy
from itertools import count as indices
from queue import Empty
from threading import Event
from time import perf_counter
from types import SimpleNamespace

import numpy as np


def _cpu_preprocessor(predictor):
    """Snapshot static preprocessing options after the first real prediction."""
    model = predictor.model
    if not predictor.done_warmup:
        raise RuntimeError('Analyze the first recording frame before enabling lookahead')
    if (not model.onnx or model.dynamic or model.fp16 or model.pt
            or predictor.device.type != 'cpu' or tuple(predictor.imgsz) != (1280, 1280)
            or model.session.get_providers()[0] != 'CUDAExecutionProvider'
            or model.session.get_provider_options()['CUDAExecutionProvider'].get('use_tf32') != '0'):
        raise RuntimeError('Recording lookahead requires the static CUDA FP32 1280 predictor')

    # BasePredictor.preprocess and pre_transform need only these model
    # attributes. Do not expose mutable ONNX bindings to the CPU producer.
    producer = copy(predictor)
    producer.model = SimpleNamespace(pt=False, dynamic=False, fp16=False, stride=model.stride)
    producer.args = copy(predictor.args)
    producer.imgsz = copy(predictor.imgsz)
    return producer.preprocess


class _PreparedInput:
    """Single-consumer handoff to Ultralytics' normal predict call."""

    def __init__(self, frame, tensor, started):
        self.frame = frame
        self.tensor = tensor
        self.started = started
        self.preprocess_ms = (perf_counter() - started) * 1000

    def __call__(self, images):
        if self.tensor is None:
            raise RuntimeError('Recording input was consumed twice')
        if len(images) != 1 or (images[0] is not self.frame.bgr
                                and not np.array_equal(images[0], self.frame.bgr)):
            raise RuntimeError('Prepared input belongs to a different recording frame')
        tensor, self.tensor = self.tensor, None
        return tensor


@contextmanager
def ordered_frames(reader, detector, count, *, enabled=False, cancelled=None):
    """Yield an iterator over exactly count offline frames from a started reader.

    Analyze each frame once before advancing. The first frame initializes the
    original predictor. A temporary predictor instance then accepts one prepared
    input per prediction. Context exit restores the original even on early stop.
    A cancellation callback, if supplied, must be safe to call from both threads.
    """
    with _ordered(reader, detector, count, enabled, cancelled, exact=True) as items:
        yield (frame for frame, _ in items)


def recording_frames(reader, detector, max_frames, stopping, publisher):
    """Use the worker iterator contract and permit clean EOF before a frame cap."""
    def cancelled():
        # A failed writer must interrupt even a wait on an empty decoder queue.
        if publisher is not None:
            publisher.raise_if_failed()
        return stopping.is_set()

    try:
        with _ordered(reader, detector, max_frames, True, cancelled, exact=False) as items:
            for frame, started in items:
                # Offline images are already BGR when the decoder enqueues them.
                yield frame, detector, started, 0.0
    except CancelledError:
        if not stopping.is_set():
            raise


@contextmanager
def _ordered(reader, detector, count, enabled, cancelled, *, exact):
    if not reader.offline or reader.simulate_live:
        raise ValueError('Recording lookahead requires an offline reader')
    if type(enabled) is not bool or ((exact or count is not None) and (type(count) is not int or count <= 0)):
        raise ValueError('Expected a positive recording frame count and a boolean lookahead option')

    stopping = Event()

    def check_running():
        if stopping.is_set() or reader.stop_event.is_set() or (cancelled is not None and cancelled()):
            raise CancelledError('Recording processing stopped')

    def check_decoder():
        try:
            error = reader.errors.get_nowait()
        except Empty:
            return
        raise RuntimeError(f'Recording decoder failed: {type(error).__name__}: {error}') from error

    def read(index):
        while True:
            check_running()
            check_decoder()
            try:
                frame = reader.frames.get(timeout=.05)
            except Empty:
                if not reader.ended.is_set():
                    continue
                # A final frame or error can arrive between timeout and EOF.
                check_decoder()
                try:
                    frame = reader.frames.get_nowait()
                except Empty:
                    if not exact:
                        return None
                    raise RuntimeError('Recording ended before its saved frame count') from None
            if frame.frame_id != index:
                raise RuntimeError(f'Unexpected recording frame order at {index}')
            return frame

    def iterate():
        first = read(1)
        if first is None:
            return
        yield first, None
        del first
        if not enabled or count == 1:
            for index in range(2, count + 1):
                yield read(index), None
            return

        import torch
        model = detector._model
        original = model.predictor
        preprocess = _cpu_preprocessor(original)
        consumer = copy(original)

        def prepare(index):
            frame = read(index)
            if frame is None:
                return None
            started = perf_counter()
            with torch.inference_mode():
                tensor = preprocess([frame.bgr])
            if (tensor.device.type != 'cpu' or tensor.dtype != torch.float32
                    or tuple(tensor.shape) != (1, 3, 1280, 1280) or not tensor.is_contiguous()):
                raise RuntimeError('Unexpected recording preprocessing output')
            return _PreparedInput(frame, tensor, started)

        with ThreadPoolExecutor(max_workers=1, thread_name_prefix='recording-preprocess') as pool:
            try:
                model.predictor = consumer
                pending = pool.submit(prepare, 2)
                frame_numbers = indices(2) if count is None else range(2, count + 1)
                for index in frame_numbers:
                    item = pending.result()
                    check_running()
                    if item is None:
                        return
                    consumer.preprocess = item
                    if not exact:
                        consumer.stages_ms = {'preprocess': item.preprocess_ms}
                    if count is None or index < count:
                        pending = pool.submit(prepare, index + 1)
                    yield item.frame, item.started
                    if item.tensor is not None:
                        raise RuntimeError('Prepared input was not consumed by the recording detector')
            finally:
                # Wake a producer blocked on an empty offline queue before
                # joining it. The caller closes the decoder after context exit.
                stopping.set()
                model.predictor = original

    frames = iterate()
    try:
        yield frames
    finally:
        frames.close()
