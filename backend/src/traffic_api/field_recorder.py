"""Independent, packet-copy main-stream recorders for the local field relay."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import math
import os
from pathlib import Path
import shutil
import subprocess
from threading import Event, Lock, Thread
from time import monotonic
from uuid import uuid4

from dataset_tools.paths import _absolute_path_without_reparse
from .field_media_archive import Archive, iter_segments, utc
from .field_profile import CAMERA_IDS
from .process_job import ProcessJob
from .study_recorder import _lock
from .field_workload import capture


def _camera(camera_id):
    if type(camera_id) is not str or camera_id not in CAMERA_IDS:
        raise ValueError(f"Expected a field camera from {CAMERA_IDS[0]} through {CAMERA_IDS[-1]}")
    return camera_id


class _Capture:
    def __init__(self, camera_id):
        self.camera_id = camera_id
        self.stop = Event()
        self.stop_reason = "stopped"
        self.deadline = math.inf
        self.shift_id = None
        self.thread = None
        self.lock = Lock()
        self.status = dict(
            camera_id=camera_id,
            desired_running=False,
            state="stopped",
            epoch=None,
            segments=0,
            bytes=0,
            last_segment_at=None,
            last_frame_at=None,
            restarts=0,
            gaps=0,
            error=None,
            free_bytes=None,
            callback_errors=0,
        )

    def update(self, **changes):
        with self.lock:
            self.status.update(changes)

    def stopping(self, seconds=0.0):
        # The control database may be stalled. Never depend on a successful
        # heartbeat, wall clock or a new command to enforce the end of a shift.
        remaining = self.deadline - monotonic()
        if remaining > 0 and seconds > 0 and self.stop.wait(min(remaining, seconds)):
            return True
        if monotonic() >= self.deadline:
            self.stop.set()
        return self.stop.is_set()

    def stats(self, archive):
        self.update(
            segments=archive.count, bytes=archive.size, gaps=archive.gaps, last_segment_at=archive.latest
        )

    def snapshot(self):
        with self.lock:
            return self.status.copy()

    def active(self):
        return self.thread is not None and self.thread.is_alive()


def _stop_process(process):
    if process.poll() is None:
        try:
            process.stdin.write(b"q\n")
            process.stdin.flush()
            process.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)


class FieldRecorder:
    """One supervisor, owner lock, catalog and capture child per enabled camera.

    No capture occurs during construction. Reconciliation requires exclusive
    ownership of that camera. Recorders never wait for model capacity.
    """

    def __init__(
        self,
        root: Path,
        *,
        port=18555,
        ffmpeg="ffmpeg",
        ffprobe="ffprobe",
        segment_seconds=5,
        min_free_bytes=2 * 1024**3,
        timeout_seconds=10,
        on_segment=None,
        identities=None,
    ):
        if (
            type(port) is not int
            or not 1 <= port <= 65535
            or type(segment_seconds) not in (int, float)
            or not 2 <= segment_seconds <= 60
            or type(min_free_bytes) is not int
            or min_free_bytes < 0
            or type(timeout_seconds) not in (int, float)
            or not math.isfinite(timeout_seconds)
            or timeout_seconds < 1
        ):
            raise ValueError("Invalid field recording settings")
        self.root = Path(os.path.abspath(root))
        self.port = port
        self.ffmpeg = str(ffmpeg)
        self.ffprobe = str(ffprobe)
        self.segment_seconds = segment_seconds
        self.min_free_bytes = min_free_bytes
        self.timeout_seconds = timeout_seconds
        self.on_segment = on_segment
        self.identities = identities or {}
        self.prior = {}
        self._control = Lock()
        self._closed = False
        self._sources = {cid: _Capture(cid) for cid in CAMERA_IDS}

    def snapshot(self, camera_id):
        return self._sources[_camera(camera_id)].snapshot()

    def iter_segments(self, camera_id, *, after=0):
        return iter_segments(self.root / _camera(camera_id), after=after)

    def _directory(self, source):
        directory = self.root / source.camera_id
        ancestor = directory
        while not ancestor.exists():
            ancestor = ancestor.parent
        _absolute_path_without_reparse(ancestor)
        directory.mkdir(parents=True, exist_ok=True)
        return _absolute_path_without_reparse(directory)

    def _archive(self, source, directory):
        def notify(segment):
            if self.on_segment:
                try:
                    self.on_segment(source.camera_id, segment)
                except Exception:
                    # The committed catalog remains available for catch-up.
                    with source.lock:
                        source.status["callback_errors"] += 1

        return Archive(
            directory,
            self.ffprobe,
            notify,
            identity=self.identities.get(source.camera_id),
            prior=self.prior.get(source.camera_id),
            on_commit=source.stats,
        )

    def recover(self, camera_id):
        source = self._sources[_camera(camera_id)]
        if source.active():
            raise RuntimeError("Stop the camera before reconciling its archive")
        directory = self._directory(source)
        with _lock(directory), self._archive(source, directory) as archive:
            archive.recover()
            source.stats(archive)
            source.update(free_bytes=shutil.disk_usage(directory).free)
        return source.snapshot()

    def start(self, camera_id, *, shift_id=None, deadline=None):
        source = self._sources[_camera(camera_id)]
        with self._control:
            if self._closed:
                raise RuntimeError("Field recorder is closed")
            if not source.active():
                source.stop.clear()
                source.stop_reason = "stopped"
                source.update(
                    desired_running=True,
                    state="starting",
                    error=None,
                    epoch=None,
                    last_frame_at=None,
                    restarts=0,
                )
                source.thread = Thread(
                    target=self._run,
                    args=(source, shift_id, deadline),
                    name="record-" + camera_id,
                    daemon=True,
                )
                source.thread.start()
        return source.snapshot()

    @staticmethod
    def _signal(source, reason="stopped"):
        if source.active():
            with source.lock:
                # A terminal publisher can finish just before its thread exits.
                if source.status["desired_running"]:
                    source.status.update(state="stopping", desired_running=False)
                    source.stop_reason = reason
                source.stop.set()
            return source.thread
        return None

    def stop(self, camera_id, *, reason="stopped"):
        source = self._sources[_camera(camera_id)]
        with self._control:
            thread = self._signal(source, reason)
        if thread:
            thread.join(timeout=20)
        return source.snapshot()

    def close(self):
        with self._control:
            self._closed = True
            workers = [self._signal(s) for s in self._sources.values()]
        deadline = monotonic() + 25
        for worker in workers:
            if worker:
                worker.join(max(0.0, deadline - monotonic()))

    def _command(self, camera_id):
        return [
            self.ffmpeg,
            "-hide_banner",
            "-nostats",
            "-loglevel",
            "error",
            "-n",
            "-stats_period",
            "0.5",
            "-progress",
            "pipe:1",
            "-rtsp_transport",
            "tcp",
            # Bounded RTSP socket buffer. Our FFmpeg treats thread_queue_size
            # as muxer-only and rejects it on the input side.
            "-buffer_size",
            "2097152",
            "-timeout",
            str(int(self.timeout_seconds * 1_000_000)),
            "-i",
            f"rtsp://127.0.0.1:{self.port}/{_camera(camera_id)}/main",
            "-map",
            "0:v:0",
            "-an",
            "-c:v",
            "copy",
            "-f",
            "segment",
            "-segment_format",
            "mp4",
            "-avoid_negative_ts",
            "disabled",
            "-segment_format_options",
            "avoid_negative_ts=disabled",
            "-segment_time",
            str(self.segment_seconds),
            "-reset_timestamps",
            "1",
            "-segment_list",
            "segments.csv",
            "-segment_list_type",
            "csv",
            "segment-%09d.mp4.part",
        ]

    def _space(self, source):
        free = shutil.disk_usage(self.root).free
        source.update(free_bytes=free)
        return free > self.min_free_bytes

    def _capture(self, source, archive):
        folder = archive.begin(source.shift_id)
        source.update(epoch=archive.epoch)
        process = subprocess.Popen(
            self._command(source.camera_id),
            cwd=folder,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            job = ProcessJob(process)
        except BaseException:
            process.kill()
            process.communicate()
            raise
        received = monotonic()
        origin = None

        def progress():
            nonlocal received, origin
            previous = 0
            for line in process.stdout:
                key, _, value = line.partition(b"=")
                if key == b"frame" and value.strip().isdigit() and int(value) > previous:
                    previous = int(value)
                    received = monotonic()
                    with source.lock:
                        if not source.stop.is_set():
                            source.status.update(last_frame_at=utc(), state="recording", error=None)
                elif key == b"out_time_us" and origin is None and previous and value.strip().isdigit():
                    # Host estimate only. The relay does not certify camera wall time.
                    origin = (datetime.now(timezone.utc) - timedelta(microseconds=int(value))).isoformat()

        # Validation, hashing and catalog callbacks can block independently of
        # FFmpeg. Keep the shift deadline, stop and disk reserve enforceable
        # while a closed clip is still being decoded.
        done = Event()
        halt = Lock()
        guard_reason = None

        def supervise():
            nonlocal guard_reason
            while not done.wait(0.2):
                try:
                    if source.stopping():
                        guard_reason = source.stop_reason
                    elif not self._space(source):
                        guard_reason = "storage_full"
                    else:
                        continue
                except OSError:
                    guard_reason = "storage_full"
                with halt:
                    if not done.is_set():
                        _stop_process(process)
                return

        guard = Thread(target=supervise, name="deadline-" + source.camera_id, daemon=True)
        monitor = Thread(target=progress, name="progress-" + source.camera_id, daemon=True)
        try:
            monitor.start()
            guard.start()
            while not source.stopping(0.2):
                if guard_reason:
                    return guard_reason
                if origin is not None:
                    archive.anchor(origin)
                if process.poll() is not None:
                    return "disconnected"
                if monotonic() - received > self.timeout_seconds:
                    return "timeout"
                try:
                    archive.collect()
                except subprocess.TimeoutExpired:
                    return "media_validation_timeout"
                except ValueError:
                    return "media_validation_failed"
                source.stats(archive)
            return source.stop_reason
        finally:
            done.set()
            try:
                with halt:
                    _stop_process(process)
            finally:
                job.close()
                if guard.ident is not None:
                    guard.join(timeout=2)
                if monitor.ident is not None:
                    monitor.join(timeout=2)
                process.stdin.close()
                process.stdout.close()
            if origin is not None:
                archive.anchor(origin)

    def _run(self, source, shift_id=None, deadline=None):
        source.shift_id = shift_id or str(uuid4())
        source.deadline = math.inf if deadline is None else deadline
        try:
            directory = self._directory(source)
            with capture(), _lock(directory), self._archive(source, directory) as archive:
                archive.recover()
                source.stats(archive)
                delay = 0.5
                while not source.stopping():
                    if not self._space(source):
                        source.update(state="storage_full", error="storage_full", desired_running=False)
                        return
                    previous = archive.count
                    reason = self._capture(source, archive)
                    archive.finish(reason)
                    source.stats(archive)
                    if reason == "storage_full":
                        source.update(state=reason, error=reason, desired_running=False)
                        return
                    if source.stop.is_set():
                        break
                    source.update(state="reconnecting", error=reason)
                    if archive.count > previous:
                        delay = 0.5
                    if source.stopping(delay):
                        break
                    source.update(restarts=source.snapshot()["restarts"] + 1)
                    delay = min(15.0, delay * 2)
            source.update(state="stopped", desired_running=False, error=None)
        except Exception as exc:
            # Leave any unfinished epoch recoverable. Avoid emitting paths or credentials.
            source.update(state="error", error=type(exc).__name__, desired_running=False)
