"""Rebuildable, process-local indexes. Admission always uses the published files.

Only ordering, file identity and immutable import metadata are cached. A directory
change or a periodic rescan reconciles external publication and recovery. Nothing
is written to the run, import or evidence directories.
"""
from __future__ import annotations

import stat
from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from traffic_api.recording_import import ImportedRecording


_REFRESH_SECONDS = 60


def _identity(path):
    info = path.lstat()
    if getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT or stat.S_ISLNK(info.st_mode):
        raise OSError('Unexpected link in recording catalog')
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


class RunCatalog:
    """Index the immutable run ordering. The controller lock serializes access."""

    def __init__(self, roots, rows):
        self._stamp = tuple(_identity(root) for root in roots)
        self._expires = monotonic() + _REFRESH_SECONDS
        self._rows = tuple(sorted(rows, reverse=True))
        self._positions = {run_id: i for i, (_, run_id) in enumerate(self._rows)}

    def current(self, roots):
        return (monotonic() < self._expires
                and self._stamp == tuple(_identity(root) for root in roots))

    def page(self, cursor, limit):
        if cursor is not None and cursor not in self._positions:
            return None
        start = 0 if cursor is None else self._positions[cursor] + 1
        end = start + limit
        items = self._rows[start:end]
        return items, items[-1][1] if end < len(self._rows) else None


def _import_stamp(directory):
    return tuple(_identity(path) for path in (directory, directory / 'manifest.json', directory / 'source.mp4'))


class ImportCatalog:
    """Reuse unchanged manifests for listings. Revalidate SHA hits from disk."""

    def __init__(self):
        self._lock = Lock()
        self._stamp = None
        self._expires = 0.
        self._entries: dict[str, tuple[tuple, ImportedRecording]] = {}
        self._by_digest: dict[str, ImportedRecording] = {}
        self._ordered: tuple[ImportedRecording, ...] = ()

    def invalidate(self):
        with self._lock:
            self._stamp = None

    def _refresh(self, root, get, valid_name):
        stamp = _identity(root)
        now = monotonic()
        previous = self._entries if now < self._expires else {}
        entries = {}
        for directory in root.iterdir():
            key = directory.name
            if not valid_name(key):
                continue
            try:
                signature = _import_stamp(directory)
                cached = previous.get(key)
                if cached is not None and signature == cached[0]:
                    entries[key] = cached
                    continue
                item = get(key)
                if item is not None and _import_stamp(directory) == signature:
                    entries[key] = (signature, item)
            except OSError:
                # Missing, linked, unreadable or concurrently replaced imports
                # cannot enter the catalog. Keep the underlying evidence intact.
                continue
        if entries != self._entries:
            self._ordered = tuple(sorted((item for _, item in entries.values()),
                                         key=lambda item: (item.created_at, item.input_id), reverse=True))
            # For duplicate media retain the newest valid import, matching list order.
            self._by_digest = {item.input_sha256: item for item in reversed(self._ordered)}
            self._entries = entries
        self._stamp = stamp
        if now >= self._expires:
            self._expires = now + _REFRESH_SECONDS

    def listing(self, root, get, valid_name):
        with self._lock:
            self._refresh(root, get, valid_name)
            return self._ordered

    def find(self, root, get, valid_name, digest):
        with self._lock:
            if self._stamp != _identity(root) or monotonic() >= self._expires:
                self._refresh(root, get, valid_name)
            candidate = self._by_digest.get(digest)
            if candidate is not None and get(candidate.input_id) != candidate:
                # A stale or damaged match may hide an older identical copy.
                self._expires = 0.
                self._refresh(root, get, valid_name)
                candidate = self._by_digest.get(digest)
            return candidate
