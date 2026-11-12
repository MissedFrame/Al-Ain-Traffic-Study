"""Supervise one FFmpeg capture process without opening a camera on import."""

from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler
import subprocess
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


class CameraSupervisor:
    """Watch one FFmpeg camera publisher and retry while explicitly enabled.

    ``open`` only starts the watchdog thread. A capture process is created only
    after ``start`` sets the desired-running flag. ``process_factory`` and
    ``clock`` are injectable so the lifecycle can be tested without hardware.
    """

    def __init__(
        self,
        name: str,
        width: int,
        height: int,
        fps: int,
        ffmpeg_path: str | Path,
        publish_url: str,
        log_dir: str | Path,
        relay_available: Callable[[], bool] | None = None,
        *,
        process_factory: Callable[..., Any] = subprocess.Popen,
        job_factory: Callable[[Any], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        retry_initial_seconds: float = 1.0,
        retry_max_seconds: float = 30.0,
        startup_timeout_seconds: float = 20.0,
        stale_timeout_seconds: float = 10.0,
        healthy_reset_seconds: float = 30.0,
        poll_interval_seconds: float = 0.2,
        terminate_timeout_seconds: float = 2.0,
    ) -> None:
        if not name.strip():
            raise ValueError("Camera name must not be empty")
        if width <= 0 or height <= 0 or fps <= 0:
            raise ValueError("Camera width, height, and fps must be positive")
        if retry_initial_seconds <= 0 or retry_max_seconds < retry_initial_seconds:
            raise ValueError("Retry delays must be positive and max >= initial")
        if min(startup_timeout_seconds, stale_timeout_seconds, poll_interval_seconds) <= 0:
            raise ValueError("Timeouts and poll interval must be positive")

        self.name = name
        self.width = width
        self.height = height
        self.fps = fps
        self.ffmpeg_path = str(ffmpeg_path)
        self.publish_url = publish_url
        self.log_dir = Path(log_dir)
        self.relay_available = relay_available or (lambda: True)

        self._process_factory = process_factory
        self._job_factory = job_factory
        self._clock = clock
        self._retry_initial = retry_initial_seconds
        self._retry_max = retry_max_seconds
        self._startup_timeout = startup_timeout_seconds
        self._stale_timeout = stale_timeout_seconds
        self._healthy_reset = healthy_reset_seconds
        self._poll_interval = poll_interval_seconds
        self._terminate_timeout = terminate_timeout_seconds

        self._lock = threading.RLock()
        self._command_lock = threading.RLock()
        self._wake = threading.Event()
        self._shutdown = False
        self._thread: threading.Thread | None = None
        self._progress_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._process: Any | None = None
        self._job: Any | None = None
        self._desired_running = False
        self._state = "stopped"
        self._restart_count = 0
        self._last_frame_at: datetime | None = None
        self._last_frame_monotonic: float | None = None
        self._last_frame_count: int | None = None
        self._last_error: str | None = None
        self._next_retry_at: datetime | None = None
        self._next_retry_monotonic: float | None = None
        self._process_started_monotonic: float | None = None
        self._healthy_since: float | None = None
        self._retry_delay = retry_initial_seconds
        self._has_recovered_before = False

    def open(self) -> dict[str, Any]:
        """Start the idle watchdog; this never opens a camera by itself."""
        with self._command_lock:
            with self._lock:
                if self._thread is None or not self._thread.is_alive():
                    self._shutdown = False
                    self._thread = threading.Thread(
                        target=self._watchdog_loop,
                        name=f"camera-watchdog-{self.name}",
                        daemon=True,
                    )
                    self._thread.start()
                return self._snapshot_locked()

    def start(self) -> dict[str, Any]:
        """Request capture; repeated calls while running are idempotent."""
        with self._command_lock:
            self.open()
            with self._lock:
                if not self._desired_running:
                    self._desired_running = True
                    self._state = "starting" if self._process is None else self._state
                    self._last_error = None
                    self._next_retry_at = None
                    self._next_retry_monotonic = None
                    self._retry_delay = self._retry_initial
                self._wake.set()
                return self._snapshot_locked()

    def stop(self) -> dict[str, Any]:
        """Clear intent first, then terminate only this supervisor's process."""
        with self._command_lock:
            with self._lock:
                self._desired_running = False
                self._state = "stopped"
                self._next_retry_at = None
                self._next_retry_monotonic = None
                process = self._process
                self._process = None
                job = self._job
                self._job = None
                readers = (self._progress_thread, self._stderr_thread)
                self._wake.set()
            self._terminate_owned_process(process)
            self._close_job(job)
            self._join_readers(readers)
            with self._lock:
                return self._snapshot_locked()

    def restart(self) -> dict[str, Any]:
        """Stop the current publisher and explicitly request a fresh one."""
        with self._command_lock:
            self.stop()
            return self.start()

    def close(self) -> dict[str, Any]:
        """Stop capture and join the watchdog thread."""
        with self._command_lock:
            self.stop()
            with self._lock:
                self._shutdown = True
                self._wake.set()
                thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(1.0, self._terminate_timeout + 1.0))
        with self._lock:
            if self._thread is thread and (thread is None or not thread.is_alive()):
                self._thread = None
            return self._snapshot_locked()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self._snapshot_locked()

    def _snapshot_locked(self) -> dict[str, Any]:
        process = self._process
        try:
            pid = process.pid if process is not None else None
        except Exception:
            pid = None
        return {
            "desired_running": self._desired_running,
            "state": self._state,
            "name": self.name,
            "width": self.width,
            "height": self.height,
            "fps": self.fps,
            "pid": pid,
            "restart_count": self._restart_count,
            "last_frame_at": self._iso(self._last_frame_at),
            "last_error": self._last_error,
            "next_retry_at": self._iso(self._next_retry_at),
        }

    @staticmethod
    def _iso(value: datetime | None) -> str | None:
        return value.isoformat().replace("+00:00", "Z") if value is not None else None

    def _watchdog_loop(self) -> None:
        while True:
            self._wake.clear()
            with self._lock:
                if self._shutdown:
                    return
                desired = self._desired_running
                process = self._process
                retry_at = self._next_retry_monotonic
                started_at = self._process_started_monotonic
                frame_at = self._last_frame_monotonic
                healthy_since = self._healthy_since

            if not desired:
                self._wake.wait(self._poll_interval)
                continue

            now = self._clock()
            if process is not None:
                try:
                    exit_code = process.poll()
                except Exception as exc:
                    exit_code = -1
                    reason = "Could not inspect FFmpeg process"
                else:
                    reason = f"FFmpeg exited with code {exit_code}"
                if exit_code is not None:
                    self._recover(process, reason)
                    continue
                if frame_at is None and started_at is not None and now - started_at >= self._startup_timeout:
                    self._recover(process, "Timed out waiting for FFmpeg frame progress")
                    continue
                if frame_at is not None and now - frame_at >= self._stale_timeout:
                    self._recover(process, "FFmpeg frame progress became stale")
                    continue
                if healthy_since is not None and now - healthy_since >= self._healthy_reset:
                    with self._lock:
                        if self._process is process:
                            self._last_error = None
                            self._retry_delay = self._retry_initial
                            self._has_recovered_before = True
                            self._healthy_since = None
                self._wake.wait(self._poll_interval)
                continue

            if retry_at is not None and now < retry_at:
                self._wake.wait(min(self._poll_interval, retry_at - now))
                continue
            self._launch_if_requested()

    def _launch_if_requested(self) -> None:
        try:
            relay_ready = bool(self.relay_available())
        except Exception:
            self._schedule_retry("Relay check failed", count_restart=False)
            return
        if not relay_ready:
            self._schedule_retry("Media relay is unavailable", count_restart=False)
            return

        with self._lock:
            if self._shutdown or not self._desired_running or self._process is not None:
                return
            self._state = "starting" if not self._has_recovered_before else "recovering"
            self._next_retry_at = None
            self._next_retry_monotonic = None
            log_path = self.log_dir / "ffmpeg.log"
            process = None
            job = None
            try:
                self.log_dir.mkdir(parents=True, exist_ok=True)
                process = self._process_factory(
                    self._ffmpeg_args(),
                    shell=False,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                    creationflags=(getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0),
                )
                job = self._create_job(process)
            except Exception as exc:
                self._terminate_owned_process(process)
                self._close_job(job)
                self._schedule_retry_locked(
                    f"Could not start FFmpeg ({type(exc).__name__})", count_restart=True
                )
                return

            self._process = process
            self._job = job
            self._progress_thread = None
            self._stderr_thread = None
            self._process_started_monotonic = self._clock()
            self._last_frame_count = None
            self._last_frame_monotonic = None
            self._healthy_since = None
            self._state = "starting" if not self._has_recovered_before else "recovering"
            self._progress_thread = threading.Thread(
                target=self._read_progress,
                args=(process,),
                name=f"camera-progress-{self.name}",
                daemon=True,
            )
            self._progress_thread.start()
            self._stderr_thread = threading.Thread(
                target=self._write_stderr_log,
                args=(process, log_path),
                name=f"camera-stderr-{self.name}",
                daemon=True,
            )
            self._stderr_thread.start()

    def _ffmpeg_args(self) -> list[str]:
        return [
            self.ffmpeg_path,
            "-hide_banner",
            "-nostdin",
            "-loglevel",
            "warning",
            "-progress",
            "pipe:1",
            "-f",
            "dshow",
            "-rtbufsize",
            "128M",
            "-video_size",
            f"{self.width}x{self.height}",
            "-framerate",
            str(self.fps),
            "-vcodec",
            "mjpeg",
            "-i",
            f"video={self.name}",
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-tune",
            "zerolatency",
            "-g",
            str(self.fps),
            "-keyint_min",
            str(self.fps),
            "-sc_threshold",
            "0",
            "-pix_fmt",
            "yuv420p",
            "-f",
            "rtsp",
            "-rtsp_transport",
            "tcp",
            self.publish_url,
        ]

    def _read_progress(self, process: Any) -> None:
        stream = getattr(process, "stdout", None)
        if stream is None:
            return
        try:
            for line in stream:
                if not line:
                    break
                key, separator, value = line.strip().partition("=")
                if separator and key == "frame":
                    try:
                        frame_count = int(value)
                    except ValueError:
                        continue
                    self._record_frame(process, frame_count)
        except (OSError, ValueError, TypeError):
            return

    @staticmethod
    def _write_stderr_log(process: Any, log_path: Path) -> None:
        """Persist FFmpeg stderr with a fixed 1 MiB file and two backups."""
        stream = getattr(process, "stderr", None)
        if stream is None:
            return
        logger = logging.getLogger(f"traffic_api.ffmpeg.{id(process)}")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        handler: RotatingFileHandler | None = None
        try:
            handler = RotatingFileHandler(log_path, maxBytes=1_048_576, backupCount=2, encoding="utf-8")
            logger.addHandler(handler)
            for line in stream:
                if not line:
                    break
                logger.info("%s", line.rstrip())
        except (OSError, ValueError):
            return
        finally:
            if handler is not None:
                logger.removeHandler(handler)
                handler.close()

    def _create_job(self, process: Any) -> Any | None:
        if self._job_factory is not None:
            return self._job_factory(process)
        if os.name != "nt":
            return None
        from traffic_api.process_job import ProcessJob

        return ProcessJob(process)

    def _record_frame(self, process: Any, frame_count: int) -> None:
        now = self._clock()
        with self._lock:
            if process is not self._process or not self._desired_running:
                return
            if frame_count <= 0 or (
                self._last_frame_count is not None and frame_count <= self._last_frame_count
            ):
                return
            self._last_frame_count = frame_count
            self._last_frame_monotonic = now
            self._last_frame_at = datetime.now(timezone.utc)
            if self._healthy_since is None:
                self._healthy_since = now
            self._state = "streaming"

    def _recover(self, process: Any, reason: str) -> None:
        with self._command_lock:
            with self._lock:
                if process is not self._process:
                    return
                self._process = None
                job = self._job
                self._job = None
                readers = (self._progress_thread, self._stderr_thread)
                self._process_started_monotonic = None
                self._last_frame_monotonic = None
                self._last_frame_count = None
                self._healthy_since = None
                if self._desired_running:
                    self._schedule_retry_locked(reason, count_restart=True)
                else:
                    self._state = "stopped"
            self._terminate_owned_process(process)
            self._close_job(job)
            self._join_readers(readers)

    def _schedule_retry(self, reason: str, *, count_restart: bool) -> None:
        with self._lock:
            if self._desired_running:
                self._schedule_retry_locked(reason, count_restart=count_restart)

    def _schedule_retry_locked(self, reason: str, *, count_restart: bool) -> None:
        if not self._desired_running:
            self._state = "stopped"
            self._next_retry_at = None
            self._next_retry_monotonic = None
            return
        if count_restart:
            self._restart_count += 1
        delay = self._retry_delay
        self._retry_delay = min(self._retry_max, self._retry_delay * 2)
        self._last_error = reason
        self._state = "recovering"
        self._has_recovered_before = True
        self._next_retry_monotonic = self._clock() + delay
        self._next_retry_at = datetime.now(timezone.utc) + timedelta(seconds=delay)

    def _terminate_owned_process(self, process: Any | None) -> None:
        if process is None:
            return
        try:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=self._terminate_timeout)
                except (subprocess.TimeoutExpired, TimeoutError):
                    process.kill()
                    process.wait(timeout=self._terminate_timeout)
        except Exception:
            try:
                process.kill()
            except Exception:
                pass

    @staticmethod
    def _close_job(job: Any | None) -> None:
        if job is not None:
            try:
                job.close()
            except Exception:
                pass

    @staticmethod
    def _join_readers(readers: tuple[threading.Thread | None, threading.Thread | None]) -> None:
        for reader in readers:
            if reader is not None and reader is not threading.current_thread():
                reader.join(timeout=1.0)

