"""Finite, pinned FFmpeg decoder behind the worker's existing reader seam.

Pixels and rational timestamps are paired from the SAME decode and checked
with showinfo's seed-zero Adler32. No PyAV shadowing or invented frame clock.
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
import hashlib
import math
import os
from pathlib import Path
import queue
import re
import subprocess
import threading
import time
from types import SimpleNamespace
import zlib

MAX_FRAME_BYTES = 32 * 1024 * 1024
MAX_STDERR_LINE = 64 * 1024
PAIR_TIMEOUT = 5.0
CLEANUP_TIMEOUT = 0.5
_EOF = object()


class NativeDecodeError(RuntimeError):
    pass


def build_ffmpeg_argv(ffmpeg: Path, source: Path) -> list[str]:
    """BF172 literal vector: only the executable and input slots vary."""
    return [str(Path(ffmpeg).resolve(strict=True)), '-nostdin', '-hide_banner',
        '-loglevel', 'info', '-nostats', '-xerror', '-hwaccel', 'none', '-threads', '1',
        '-filter_threads', '1', '-protocol_whitelist', 'file,pipe', '-copyts', '-noautorotate',
        '-i', str(Path(source).resolve(strict=True)), '-map', '0:v:0', '-an', '-sn', '-dn',
        '-vf', 'format=bgr24,showinfo', '-fps_mode', 'passthrough', '-threads', '1',
        '-f', 'rawvideo', '-pix_fmt', 'bgr24', 'pipe:1']


def _hash(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _pinned_file(path, expected):
    if not isinstance(expected, str) or not re.fullmatch('[0-9a-fA-F]{64}', expected):
        raise NativeDecodeError('Invalid pinned decoder hash')
    try:
        if '://' in str(path):
            raise NativeDecodeError('Only a finite local decoder file is allowed')
        resolved = Path(path).resolve(strict=True)
        if not resolved.is_file() or _hash(resolved) != expected.lower():
            raise NativeDecodeError('Pinned decoder file/hash mismatch')
        return resolved
    except (OSError, ValueError):
        raise NativeDecodeError('Pinned decoder file unavailable') from None


@dataclass(frozen=True)
class _Frame:
    raw: bytes
    width: int
    height: int
    pts: int
    time_base: Fraction

    def to_ndarray(self, format='bgr24'):
        if format != 'bgr24':
            raise NativeDecodeError('Only native paired BGR24 is available')
        import numpy as np
        return np.frombuffer(self.raw, dtype=np.uint8).reshape(self.height, self.width, 3).copy()


class NativeFileModule:
    def __init__(self, *, ffmpeg: Path, ffmpeg_sha256: str, source: Path, source_sha256: str):
        self.ffmpeg = _pinned_file(ffmpeg, ffmpeg_sha256)
        self.source = _pinned_file(source, source_sha256)
        self.ffmpeg_sha256 = ffmpeg_sha256.lower()
        self.source_sha256 = source_sha256.lower()
        self._containers = []
        self._lock = threading.Lock()

    def open(self, source, mode='r', options=None, timeout=(5, 5)):
        # LatestFrameReader supplies this exact local-file policy to PyAV.
        # Native decoding still uses its pinned file-only input and pipe output
        # argv. Never forward arbitrary reader options to FFmpeg.
        local_file = {'protocol_whitelist': 'file', 'enable_drefs': '0'}
        if (mode != 'r' or options not in (None, {}, local_file)
                or not isinstance(timeout, (tuple, list)) or len(timeout) != 2):
            raise NativeDecodeError('Unsupported native decoder options')
        if any(type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= PAIR_TIMEOUT for value in timeout):
            raise NativeDecodeError('Native decoder timeout must be finite and bounded')
        if _pinned_file(source, self.source_sha256) != self.source:
            raise NativeDecodeError('Native decoder input differs from pinned source')
        _pinned_file(self.ffmpeg, self.ffmpeg_sha256)
        with self._lock:
            if any(not container.closed for container in self._containers):
                raise NativeDecodeError('Only one native decode may be active')
            container = _Container(self, min(timeout))
            self._containers.append(container)
            return container

    def close_all(self) -> None:
        with self._lock:
            containers = tuple(self._containers)
        failure = None
        for container in containers:
            try: container.close()
            except NativeDecodeError as error: failure = error
        if failure is not None:
            raise failure


class _Container:
    def __init__(self, owner, timeout):
        self.streams = SimpleNamespace(video=[SimpleNamespace(thread_type=None)])
        self.result = {'paired_frames': 0, 'natural_eof': False, 'cancelled': False,
                       'lookahead_metadata': 0, 'returncode': None}
        self.closed = False
        self._timeout = timeout
        self._raw = queue.Queue(maxsize=8)
        self._metadata = queue.Queue(maxsize=4)
        self._stop = threading.Event()
        self._close_lock = threading.Lock()
        self._error_lock = threading.Lock()
        self._failure = None
        self._failed = False
        self._base = None
        self._shape = None
        self._metadata_seen = 0
        self._buffer = b''
        self._used = False
        self._threads = []
        self._process = None
        try:
            self._process = subprocess.Popen(build_ffmpeg_argv(owner.ffmpeg, owner.source),
                shell=False, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                bufsize=0, cwd=str(Path.cwd().resolve()), env=os.environ.copy(),
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0)
            # Never open DEVNULL/NUL under the task's existing file guard.
            self._process.stdin.close()
            for name, target in (('native-bgr-pump', self._pump_raw), ('native-clock-pump', self._pump_metadata)):
                thread = threading.Thread(name=name, target=target, daemon=True)
                self._threads.append(thread)
                thread.start()
        except Exception as error:
            self._failed = True
            self.close()
            raise NativeDecodeError('Native decoder startup failed: ' + type(error).__name__) from None

    def __enter__(self):
        return self

    def __exit__(self, kind, value, traceback):
        if kind is not None:
            self._failed = True
        self.close()
        return False

    def _fail(self, message):
        with self._error_lock:
            if self._failure is None:
                self._failure = NativeDecodeError(message)

    def _offer(self, channel, value):
        while not self._stop.is_set():
            try:
                channel.put(value, timeout=.05)
                return
            except queue.Full:
                continue

    def _pump_raw(self):
        try:
            while not self._stop.is_set():
                chunk = self._process.stdout.read(65536)
                if not chunk:
                    self._offer(self._raw, _EOF)
                    return
                if len(chunk) > 65536:
                    raise NativeDecodeError('Oversized native pixel chunk')
                self._offer(self._raw, chunk)
        except Exception:
            if not self._stop.is_set(): self._fail('Native pixel pipe failed')

    def _pump_metadata(self):
        try:
            while not self._stop.is_set():
                raw = self._process.stderr.readline(MAX_STDERR_LINE + 1)
                if not raw:
                    self._offer(self._metadata, _EOF)
                    return
                if len(raw) > MAX_STDERR_LINE:
                    raise NativeDecodeError('Native metadata line exceeds bound')
                line = raw.decode('utf-8', errors='replace')
                if re.search(r'\bdisplaymatrix\b|\brotation\s*(?:of|:)', line, re.I):
                    rotation = re.search(r'rotation\s*(?:of|:)?\s*([+-]?[0-9]+(?:\.[0-9]+)?)', line, re.I)
                    if rotation is None or float(rotation.group(1)) != 0:
                        raise NativeDecodeError('Unsupported native rotation metadata')
                match = re.search(r'config in time_base:\s*([0-9]+)/([0-9]+)', line)
                if match:
                    num, den = map(int, match.groups())
                    if not 0 < num < 2**63 or not 0 < den < 2**63:
                        raise NativeDecodeError('Invalid native rational time base')
                    base = Fraction(num, den)
                    if self._base is not None and self._base != base:
                        raise NativeDecodeError('Native time base changed')
                    self._base = base
                if 'showinfo' not in line or not re.search(r'\bn:\s*', line):
                    continue
                frame = re.search(r'\bn:\s*([0-9]+)\s+pts:\s*(-?[0-9]+)\b', line)
                shape = re.search(r'\bs:([0-9]+)x([0-9]+)\b', line)
                fmt = re.search(r'\bfmt:([^\s]+)', line)
                checksum = re.search(r'\bchecksum:([0-9A-Fa-f]{8})\b', line)
                if not frame or not shape or not fmt or not checksum or self._base is None:
                    raise NativeDecodeError('Incomplete native frame metadata')
                n, pts = map(int, frame.groups())
                width, height = map(int, shape.groups())
                if not -(2**63) <= pts < 2**63 or fmt.group(1) != 'bgr24' or not width or not height or width * height * 3 > MAX_FRAME_BYTES:
                    raise NativeDecodeError('Unsupported native frame dimensions/clock/format')
                if self._shape is not None and self._shape != (width, height):
                    raise NativeDecodeError('Native frame dimensions changed')
                self._shape = (width, height)
                self._metadata_seen += 1
                self._offer(self._metadata, (n, pts, self._base, width, height, checksum.group(1).upper()))
        except Exception as error:
            if not self._stop.is_set():
                self._fail(str(error) if isinstance(error, NativeDecodeError) else 'Native metadata pipe failed')

    def _take(self, channel, deadline):
        while True:
            if self._failure is not None:
                raise self._failure
            if self._stop.is_set():
                raise NativeDecodeError('Native decoder was closed')
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise NativeDecodeError('Native pixel/metadata pairing timed out')
            try: return channel.get(timeout=min(.05, remaining))
            except queue.Empty: continue

    def _pixels(self, size, deadline):
        result = bytearray()
        while len(result) < size:
            if not self._buffer:
                chunk = self._take(self._raw, deadline)
                if chunk is _EOF:
                    raise NativeDecodeError('Truncated native frame')
                self._buffer = chunk
            count = min(size - len(result), len(self._buffer))
            result.extend(self._buffer[:count])
            self._buffer = self._buffer[count:]
        return bytes(result)

    def decode(self, stream):
        if self._used or stream is not self.streams.video[0]:
            raise NativeDecodeError('Native decode stream cannot be reused')
        self._used = True
        previous = None
        try:
            while True:
                deadline = time.monotonic() + self._timeout
                metadata = self._take(self._metadata, deadline)
                if metadata is _EOF:
                    if self._buffer or self._take(self._raw, deadline) is not _EOF:
                        raise NativeDecodeError('Native pixels lack matching metadata')
                    try: code = self._process.wait(timeout=max(0., deadline - time.monotonic()))
                    except subprocess.TimeoutExpired: raise NativeDecodeError('Native exit timed out') from None
                    self.result['returncode'] = code
                    if code != 0:
                        raise NativeDecodeError('Native decoder exited nonzero')
                    if self._failure is not None: raise self._failure
                    self.result['natural_eof'] = True
                    return
                n, pts, base, width, height, checksum = metadata
                instant = pts * base
                if n != self.result['paired_frames'] or (previous is not None and instant <= previous):
                    raise NativeDecodeError('Native frame order/timestamp mismatch')
                raw = self._pixels(width * height * 3, deadline)
                if f'{zlib.adler32(raw, 0) & 0xffffffff:08X}' != checksum:
                    raise NativeDecodeError('Native pixel/timestamp checksum mismatch')
                previous = instant
                self.result['paired_frames'] += 1
                yield _Frame(raw, width, height, pts, base)
        except NativeDecodeError:
            if not self._stop.is_set(): self._failed = True
            raise

    def close(self) -> dict:
        with self._close_lock:
            if self.closed:
                return dict(self.result)
            self._stop.set()
            self.result['cancelled'] = not self.result['natural_eof'] and not self._failed
            deadline = time.monotonic() + CLEANUP_TIMEOUT
            process = self._process
            cleanup_error = None
            try:
                if process is not None:
                    if process.poll() is None:
                        process.terminate()
                        try: process.wait(timeout=min(.15, max(0., deadline - time.monotonic())))
                        except subprocess.TimeoutExpired:
                            process.kill()
                            try: process.wait(timeout=min(.15, max(0., deadline - time.monotonic())))
                            except subprocess.TimeoutExpired: pass
                for thread in self._threads:
                    # Thread.start can fail after the thread was registered.
                    # Joining that object is itself an error and masks startup.
                    if thread.ident is not None and thread is not threading.current_thread():
                        thread.join(timeout=max(0., deadline - time.monotonic()))
            except Exception:
                cleanup_error = NativeDecodeError('Native decoder cleanup failed')
            finally:
                self.result['lookahead_metadata'] = max(0, self._metadata_seen - self.result['paired_frames'])
                self.result['returncode'] = process.poll() if process is not None else None
                stopped = (process is None or process.poll() is not None) and not any(
                    thread.is_alive() for thread in self._threads)
                if stopped:
                    if process is not None:
                        for stream in (process.stdout, process.stderr):
                            try: stream.close()
                            except Exception:
                                cleanup_error = NativeDecodeError('Native decoder pipe cleanup failed')
                    self.closed = True
                else:
                    cleanup_error = NativeDecodeError('Native decoder cleanup incomplete')
            if cleanup_error is not None:
                raise cleanup_error
            return dict(self.result)
