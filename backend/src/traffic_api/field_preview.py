"""Publish one fresh camera JPEG at a time, independently of the recording thread."""

from datetime import datetime, timezone
import os
from pathlib import Path
import tempfile
from threading import Event, Thread
import time


MAX_JPEG = 1_000_000
FRESH_SECONDS = 5


def fresh_at(path):
    return _read(path, stamp_only=True)


def read_frame(path):
    return _read(path, stamp_only=False)


def _read(path, *, stamp_only):
    # Check the same open file that supplies the bytes. An atomic replacement
    # between stat() and open() must never make an older frame look current.
    try:
        if path.resolve() != path:
            return None
        with path.open("rb") as stream:
            stat = os.fstat(stream.fileno())
            if not 4 <= stat.st_size <= MAX_JPEG:
                return None
            if stamp_only:
                data = stream.read(2)
                stream.seek(-2, os.SEEK_END)
                data += stream.read(2)
            else:
                data = stream.read(MAX_JPEG + 1)
        if (0 <= time.time() - stat.st_mtime < FRESH_SECONDS and len(data) <= MAX_JPEG
                and data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9")):
            return datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat() if stamp_only else data
    except (OSError, ValueError, OverflowError):
        pass
    return None


def _publish(path, data, stopping=None):
    # Windows readers may hold the previous JPEG without FILE_SHARE_DELETE.
    # Retry the swap briefly without terminating FFmpeg or touching the old mtime.
    received = time.time()
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    staged = Path(tmp.name)
    try:
        with tmp:
            tmp.write(data)
        # Never present a delayed disk write as a newly received image.
        os.utime(staged, (received, received))
        for attempt in range(4):
            if stopping is not None and stopping.is_set():
                return False
            if not 0 <= time.time() - received < FRESH_SECONDS:
                return False
            try:
                os.replace(staged, path)
                return True
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(0.02)
    finally:
        staged.unlink(missing_ok=True)


class Preview:
    """Drain an FFmpeg MJPEG pipe. A failed write cannot stop the main recorder."""

    def __init__(self, child, path):
        self.child = child
        self.path = path
        self.started = time.monotonic()
        self.stopping = Event()
        self.updated = None
        self.errors = 0
        self.thread = Thread(target=self._pump, daemon=True, name="preview-" + path.stem)
        self.thread.start()

    def _pump(self):
        data = bytearray()
        try:
            while not self.stopping.is_set() and (block := self.child.process.stdout.read1(65536)):
                data.extend(block)
                while (end := data.find(b"\xff\xd9")) >= 0:
                    frame = data[:end + 2]
                    del data[:end + 2]
                    if len(frame) > MAX_JPEG or not frame.startswith(b"\xff\xd8"):
                        self.errors += 1
                        continue
                    try:
                        received = time.monotonic()
                        if not _publish(self.path, frame, self.stopping):
                            self.errors += 1
                            return
                        self.updated = received
                    except OSError:
                        self.errors += 1
                if len(data) > MAX_JPEG:
                    self.errors += 1
                    return
        except OSError:
            self.errors += 1

    def failed(self):
        if not self.thread.is_alive() or self.child.process.poll() is not None:
            return True
        # A connected process can stop producing pictures. The warmup allowance
        # only controls restarts, never the five-second freshness test.
        return (time.monotonic() - self.started > 10 if self.updated is None
                else time.monotonic() - self.updated >= FRESH_SECONDS)

    def close(self):
        self.stopping.set()
        self.child.close()
        self.thread.join(1)
        self.child.process.stdout.close()
