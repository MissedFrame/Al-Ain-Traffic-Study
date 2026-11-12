"""One ordered output stage with bounded backpressure and failure propagation."""
from collections import deque
import queue
import threading
import time
from typing import Any, Callable


_END = object()


class FramePublisher:
    """Overlap encoding with detection without discarding analyzed results.

    At most one item is being encoded and one item is waiting. A full queue
    blocks the producer; this class never replaces or reorders frame results.
    """

    def __init__(self, encode: Callable[[Any], dict], emit: Callable[[dict], None]):
        self._encode = encode
        self._emit = emit
        self._queue: queue.Queue = queue.Queue(maxsize=1)
        self._errors: queue.Queue[BaseException] = queue.Queue(maxsize=1)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="frame-output", daemon=True)
        self._thread.start()

    def raise_if_failed(self) -> None:
        try:
            error = self._errors.get_nowait()
        except queue.Empty:
            return
        # Keep the failure observable to both submit and close.
        self._errors.put_nowait(error)
        raise RuntimeError(f"Frame output failed: {type(error).__name__}: {error}") from error

    def submit(self, frame: Any) -> None:
        enqueued_at=time.perf_counter()
        while True:
            self.raise_if_failed()
            if self._stop.is_set():
                raise RuntimeError("Frame output has stopped")
            try:
                self._queue.put((frame,enqueued_at), timeout=0.05)
                return
            except queue.Full:
                continue

    def close(self, timeout: float = 6.0) -> None:
        """Drain successful EOF/max-frame output; bound an unresponsive writer."""
        self.raise_if_failed()
        if self._stop.is_set():
            return
        deadline = time.perf_counter() + timeout
        try:
            while True:
                self.raise_if_failed()
                remaining = deadline - time.perf_counter()
                if remaining <= 0:
                    raise RuntimeError("Frame output did not drain before shutdown")
                try:
                    self._queue.put(_END, timeout=min(remaining, 0.05))
                    break
                except queue.Full:
                    continue
            self._thread.join(timeout=max(0.0, deadline - time.perf_counter()))
            self.raise_if_failed()
            if self._thread.is_alive():
                raise RuntimeError("Frame output did not stop before shutdown")
            self._stop.set()
        except BaseException:
            self.abort()
            raise

    def abort(self) -> None:
        """Discard pending output after failure; the parent owns process exit."""
        self._stop.set()
        if threading.current_thread() is not self._thread:
            self._thread.join(timeout=1.0)

    def _run(self) -> None:
        completed: deque[float] = deque(maxlen=20)
        try:
            while not self._stop.is_set():
                try:
                    frame = self._queue.get(timeout=0.1)
                except queue.Empty:
                    continue
                if frame is _END:
                    return
                frame,enqueued_at=frame
                metadata=getattr(frame,'metadata',None)
                if isinstance(metadata,dict):
                    metadata.setdefault('stages_ms',{})['output_queue_wait']=round((time.perf_counter()-enqueued_at)*1000,4)
                result = self._encode(frame)
                if self._stop.is_set():
                    return
                completed.append(time.perf_counter())
                result["inference_fps"] = round(
                    (len(completed) - 1) / max(completed[-1] - completed[0], 1e-6), 3
                ) if len(completed) > 1 else 0.0
                self._emit(result)
        except BaseException as error:
            self._errors.put_nowait(error)
