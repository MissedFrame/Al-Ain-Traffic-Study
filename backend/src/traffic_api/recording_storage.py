"""Versioned Studio storage. Existing raw traces and retained copies stay readable."""
from __future__ import annotations

from contextlib import contextmanager
import gzip
import hashlib
import io
import os
from pathlib import Path
import shutil
import stat
from tempfile import NamedTemporaryFile
import zlib


def worker_path(directory: Path) -> Path:
    raw = directory / 'worker.ndjson'
    archive = directory / 'worker.ndjson.gz'
    if os.path.lexists(archive):
        if os.path.lexists(raw):
            raise ValueError('Ambiguous worker evidence')
        return archive
    return raw


@contextmanager
def read_worker(path: Path):
    """Hash decoded lines as before. fileno() still identifies the stored object."""
    if path.suffix == '.gz':
        try:
            with gzip.open(path, 'rb') as data:
                yield data
        except (gzip.BadGzipFile, EOFError, zlib.error) as exc:
            raise ValueError('Damaged compressed worker evidence') from exc
    else:
        with path.open('rb') as data:
            yield data


@contextmanager
def write_worker(directory: Path, *, compress: bool, native_newlines: bool):
    if any(os.path.lexists(directory / name) for name in ('worker.ndjson', 'worker.ndjson.gz')):
        raise FileExistsError('Recording evidence already exists')
    path = directory / ('worker.ndjson.gz' if compress else 'worker.ndjson')
    with path.open('xb') as stored:
        payload = gzip.GzipFile(filename='', mode='wb', fileobj=stored, compresslevel=1, mtime=0) if compress else stored
        text = io.TextIOWrapper(payload, encoding='utf-8', newline=None if native_newlines else '\n')
        try:
            yield text
        finally:
            text.flush()
            text.detach()
            if compress:
                payload.close()  # Trailer and CRC must reach disk before the run can be sealed.
            stored.flush()
            os.fsync(stored.fileno())


def _check(path: Path, *, directory=False):
    info = path.lstat()
    if (getattr(info, 'st_file_attributes', 0) & 0x400
            or not (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode)):
        raise ValueError('Unsafe recording store entry')
    return info


def _verify(path: Path, digest: str, length: int):
    before = _check(path)
    with path.open('rb') as source:
        if not os.path.samestat(before, os.fstat(source.fileno())):
            raise ValueError('Recording changed during retention')
        actual = hashlib.file_digest(source, 'sha256').hexdigest()
    after = _check(path)
    if (actual != digest or length != after.st_size or before.st_mtime_ns != after.st_mtime_ns
            or not os.path.samestat(before, after)):
        raise ValueError('Retained video does not match the admitted source')


def retain_video(private: Path, source: Path, directory: Path, digest: str, length: int):
    """Publish an independent master on Windows and hard-link immutable run views.

    POSIX link creation changes ctime and invalidates earlier sealed fingerprints.
    Other filesystems fall back to an independent, verified per-run copy.
    """
    if len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest):
        raise ValueError('Invalid content digest')
    _check(private, directory=True)
    _check(directory, directory=True)
    _check(source)
    target = directory / 'retained-input.mp4'
    if os.path.lexists(target):
        raise FileExistsError('Retained input already exists')
    if os.name == 'nt':
        store = private
        for part in ('media', 'sha256'):
            store = store / part
            store.mkdir(exist_ok=True)
            _check(store, directory=True)
        master = store / (digest + '.mp4')
        if not os.path.lexists(master):
            with NamedTemporaryFile(dir=store, delete=False) as temp:
                staging = Path(temp.name)
                try:
                    with source.open('rb') as data:
                        shutil.copyfileobj(data, temp, length=1024 * 1024)
                    temp.flush()
                    os.fsync(temp.fileno())
                except BaseException:
                    temp.close()
                    staging.unlink(missing_ok=True)
                    raise
            try:
                _verify(staging, digest, length)
                try:
                    staging.rename(master)  # Windows rename never replaces an existing destination.
                except FileExistsError:
                    pass
            finally:
                staging.unlink(missing_ok=True)
        _verify(master, digest, length)
        master.chmod(stat.S_IREAD)
        try:
            os.link(master, target)
        except FileExistsError:
            raise
        except OSError:
            pass
        else:
            if not os.path.samestat(_check(master), _check(target)):
                raise ValueError('Retained link identity changed')
            return 'sha256-link-v1'
    with source.open('rb') as data, target.open('xb') as output:
        shutil.copyfileobj(data, output, length=1024 * 1024)
        output.flush()
        os.fsync(output.fileno())
    _verify(target, digest, length)
    return 'copy-v1'
