"""Cross-process admission for local field recording and bulk transfers.

Use a separate, empty SQLite file for its OS locks only. No campaign database
or transaction is held during a download. Process exit also releases the locks.
"""

from contextlib import closing, contextmanager, ExitStack
from contextvars import ContextVar
from functools import wraps
import os
from pathlib import Path
import sqlite3
import tempfile

from dataset_tools.paths import _absolute_path_without_reparse


class WorkloadBusy(ValueError):
    """Safe status for the local operator."""


def _path():
    base = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir())
    directory = base / "AlAinTraffic"
    directory.mkdir(exist_ok=True, parents=True)
    return _absolute_path_without_reparse(directory) / "field-workload.sqlite3"


@contextmanager
def _lease(*, recording):
    with ExitStack() as stack:
        try:
            path = _path()
            if os.path.lexists(path) and (not path.is_file() or path.resolve() != path):
                raise ValueError("Invalid lock file")
            db = stack.enter_context(closing(sqlite3.connect(path, timeout=0, check_same_thread=False)))
            db.execute("PRAGMA trusted_schema=OFF")
            # WAL would permit simultaneous readers and writers. Never use it for admission.
            if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
                raise ValueError("Invalid lock mode")
            db.execute("BEGIN" if recording else "BEGIN EXCLUSIVE")
            db.execute("SELECT count(*) FROM sqlite_schema").fetchone()
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                if recording:
                    raise WorkloadBusy("Finish the export or backup before recording.") from None
                raise WorkloadBusy("Finish recording or the other transfer before exporting or backing up.") from None
            raise WorkloadBusy("Check local storage for the field workload lock.") from None
        except (ValueError, OSError, sqlite3.Error):
            raise WorkloadBusy("Check local storage for the field workload lock.") from None
        yield


def capture():
    """Shared by concurrent cameras. Keep each lease until its last segment is closed."""
    return _lease(recording=True)


# A desktop backup nests field snapshots. HSR exports also invoke the raw ZIP writer.
_inside = ContextVar("field_bulk_transfer", default=False)


@contextmanager
def transfer():
    if _inside.get():
        yield
        return
    with _lease(recording=False):
        token = _inside.set(True)
        try:
            yield
        finally:
            _inside.reset(token)


class _Delivery:
    """The ZIP remains protected until CLI copy, download or cancellation closes it."""

    def __init__(self, stream, stack):
        self._stream = stream
        self._stack = stack

    def __getattr__(self, name):
        return getattr(self._stream, name)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self._stack.close()


def protected_export(function):
    @wraps(function)
    def build(*args, **kwargs):
        if _inside.get() or ("raw_files" in kwargs and not kwargs["raw_files"]):
            return function(*args, **kwargs)
        with ExitStack() as stack:
            stack.enter_context(_lease(recording=False))
            token = _inside.set(True)
            try:
                stream = function(*args, **kwargs)
                stack.callback(stream.close)
                return _Delivery(stream, stack.pop_all())
            finally:
                # Reset in this thread. The response may close the stream in another thread.
                _inside.reset(token)

    return build
