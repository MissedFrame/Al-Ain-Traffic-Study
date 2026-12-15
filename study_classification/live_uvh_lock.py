"""Nonblocking cross-process reservation for this checkout's single GPU."""

from contextlib import contextmanager
from pathlib import Path
import errno
import os


@contextmanager
def gpu_reservation(root):
    # Keep the lock file stable. Closing the handle releases the OS lock, even
    # if an inference process exits unexpectedly. Never remove a live lock file.
    path = Path(root) / '.toolchain' / '.traffic-gpu.lock'
    with path.open('a+b') as handle:
        try:
            if os.name == 'nt':
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            raise BlockingIOError('The traffic GPU is busy with another analysis') from exc
        yield
