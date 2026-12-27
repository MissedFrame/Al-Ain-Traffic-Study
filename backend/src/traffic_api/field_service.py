"""Opt-in field capture service. The dashboard may restart without closing recorders."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from itertools import islice
import json
import sqlite3
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
from threading import Event, Thread
import time

from .field_store import FieldStore, field_home, load_config
from .field_profile import OVERHEAD_PROFILES
from .field_recorder import FieldRecorder
from .field_preview import Preview, FRESH_SECONDS
from .field_scheduler import Scheduler
from .process_job import ProcessJob
from .python_runtime import environment_python
from .study_recorder import _lock

ROOT = Path(__file__).resolve().parents[3]
HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def relay_config(config):
    paths = {}
    for spec in config.cameras:
        for stream in ("main", "sub"):
            url = getattr(spec, stream)
            if url:
                paths[spec.camera_id + "/" + stream] = {
                    "source": url,
                    "sourceOnDemand": True,
                    "sourceOnDemandCloseAfter": "1s",
                    "rtspTransport": "tcp",
                }
    return dict(
        logDestinations=["stdout"],
        # Leave room for simultaneous IDR bursts while the recorder or disk
        # is briefly busy. MediaMTX requires a power of two, per reader.
        writeQueueSize=2048,
        rtspAddress=f"127.0.0.1:{config.relay_port}",
        rtspTransports=["tcp"],
        rtmp=False,
        hls=False,
        webrtc=False,
        srt=False,
        moq=False,
        api=False,
        metrics=False,
        pprof=False,
        playback=False,
        authInternalUsers=[dict(user="any", ips=["127.0.0.1/32"], permissions=[{"action": "read"}])],
        paths=paths,
    )


class Child:
    def __init__(self, args, home, *, stdout=subprocess.DEVNULL):
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("MTX_", "RTSP_"))}
        self.process = subprocess.Popen(
            args,
            cwd=home,
            env=env,
            stdout=stdout,
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=HIDDEN,
        )
        try:
            self.job = ProcessJob(self.process)
        except BaseException:
            self.process.kill()
            self.process.wait()
            raise

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
        self.job.close()
        self.process.wait(timeout=5)


class Streams:
    def __init__(self, home, config, ffmpeg):
        self.config, self.home, self.ffmpeg = config, home, ffmpeg
        self.previews = {}
        self.preview_restarts = {}
        self.preview_errors = {}
        self.retry = {}
        self.relay = None
        self.restart_at = 0
        self.directory = home / "preview"
        self.directory.mkdir(exist_ok=True)
        if self.directory.resolve() != self.directory:
            raise ValueError("Invalid preview location")
        # This private generated file carries the configured RTSP credentials.
        self.file = home / "relay.generated.yml"
        if self.file.is_symlink() or self.file.is_dir():
            raise ValueError("Unsafe field relay configuration path")
        self.file.unlink(missing_ok=True)
        with self.file.open("x", encoding="utf-8") as stream:
            json.dump(relay_config(config), stream)
        if os.name != "nt":
            self.file.chmod(0o600)

    def ready(self):
        if self.relay and self.relay.process.poll() is None:
            return True
        if self.relay:
            self.relay.close()
            self.relay = None
        if time.monotonic() < self.restart_at:
            return False
        self.restart_at = time.monotonic() + 5
        address = ("127.0.0.1", self.config.relay_port)
        try:
            with socket.socket() as check:
                if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    check.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                check.bind(address)
            self.relay = Child([str(ROOT / ".toolchain/mediamtx/mediamtx.exe"), str(self.file)], self.home)
            for _ in range(25):
                if self.relay.process.poll() is not None:
                    break
                try:
                    with socket.create_connection(address, timeout=0.1):
                        return True
                except OSError:
                    time.sleep(0.08)
        except OSError:
            pass
        if self.relay:
            self.relay.close()
            self.relay = None
        return False

    def preview(self, spec, wanted):
        cid = spec.camera_id
        last = self.previews.get(cid)
        target = self.directory / (cid + ".jpg")
        if last and (not wanted or last.failed()):
            last.close()
            self.preview_errors[cid] = self.preview_errors.get(cid, 0) + last.errors
            del self.previews[cid]
            if wanted:
                self.preview_restarts[cid] = self.preview_restarts.get(cid, 0) + 1
                self.retry[cid] = time.monotonic() + 2
        if not spec.sub or not wanted:
            return False
        if cid not in self.previews and time.monotonic() >= self.retry.get(cid, 0):
            if target.is_symlink():
                return False
            # Do not serve a prior camera session as a fresh preview.
            target.unlink(missing_ok=True)
            args = [
                self.ffmpeg,
                "-nostdin",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-rtsp_transport",
                "tcp",
                "-timeout",
                "8000000",
                "-analyzeduration",
                "500000",
                "-probesize",
                "131072",
                "-threads",
                "1",
                "-i",
                f"rtsp://127.0.0.1:{self.config.relay_port}/{cid}/sub",
                "-an",
                "-vf",
                # Select actual decoded pictures. The fps filter can duplicate
                # old pictures to fill a gap in source timestamps.
                r"select=isnan(prev_selected_t)+gte(t-prev_selected_t\,1),scale=384:-2",
                "-fps_mode",
                "passthrough",
                "-threads",
                "1",
                "-q:v",
                "5",
                "-c:v",
                "mjpeg",
                "-flush_packets",
                "1",
                "-f",
                "image2pipe",
                "pipe:1",
            ]
            child = Child(args, self.home, stdout=subprocess.PIPE)
            try:
                self.previews[cid] = Preview(child, target)
            except BaseException:
                child.close()
                raise
        # The API validates the actual JPEG at read time. Keep its file I/O
        # out of the recorder control loop.
        current = self.previews.get(cid)
        return bool(current and current.updated is not None and time.monotonic() - current.updated < FRESH_SECONDS)

    def health(self, cid):
        current = self.previews.get(cid)
        return dict(
            preview_running=bool(current and not current.failed()),
            preview_restarts=self.preview_restarts.get(cid, 0),
            preview_write_errors=self.preview_errors.get(cid, 0) + (current.errors if current else 0),
        )

    def close(self):
        for job in self.previews.values():
            job.close()
        if self.relay:
            self.relay.close()
        self.file.unlink(missing_ok=True)


def required_bytes(config, controls, now):
    """Conservatively reserve remaining minutes for every requested camera at its peak rate."""
    return config.reserve_gib * 1024**3 + sum(
        max(0, controls[s.camera_id]["until"] - now) * s.max_mbps * 125000 * 1.2 for s in config.cameras
    )


def check_capacity(config, home):
    directory = config.archive_root(home)
    while not directory.exists():
        if directory == directory.parent:
            raise OSError("Archive drive unavailable")
        directory = directory.parent
    if not directory.is_dir():
        raise ValueError("Archive must be a directory")
    available = shutil.disk_usage(directory).free
    requested = {c.camera_id: {"until": config.shift_hours * 3600} for c in config.cameras}
    return available, required_bytes(config, requested, 0)


def ensure_capacity(config, home, controls, now):
    """Called inside the acceptance transaction before activating analysis or capture."""
    directory = config.archive_root(home)
    if shutil.disk_usage(directory).free < required_bytes(config, controls, now):
        raise ValueError("Insufficient free space for the requested recording window.")


class FieldService:
    def __init__(self, home, config):
        self.home, self.config = home, config
        self.store = FieldStore(home)
        self.archive = config.archive_root(home)
        self.cameras = {s.camera_id: s for s in config.cameras}
        self.scheduler = Scheduler(ROOT, self.store, config)
        self.ffmpeg = str(ROOT / ".toolchain/ffmpeg/bin/ffmpeg.exe")
        from .field_store import camera_identity

        self.recorder = FieldRecorder(
            self.archive,
            port=config.relay_port,
            ffmpeg=self.ffmpeg,
            ffprobe=str(ROOT / ".toolchain/ffmpeg/bin/ffprobe.exe"),
            segment_seconds=config.segment_seconds,
            min_free_bytes=config.reserve_gib * 1024**3,
            on_segment=self.add,
            identities={cid: camera_identity(spec) for cid, spec in self.cameras.items()},
        )
        self.stops = {}
        self.active = set()
        self.unavailable = set()
        self._deadlines = {}
        self._delivered = {cid: 0 for cid in self.cameras}
        self._dirty = {cid: Event() for cid in self.cameras}
        self._denials = {}
        self._degraded = False

    def add(self, cid, segment):
        # The archive commit is the durable handoff. A notification only wakes
        # the importer. No control DB I/O or waiting in any FFmpeg supervisor.
        self._dirty[cid].set()

    def reconcile(self):
        # Startup validates ownership and file metadata, including older rows
        # whose delivery failed before the previous process stopped.
        for cid, spec in self.cameras.items():
            try:
                with self.store.db() as db:
                    prior = db.execute(
                        "SELECT epoch,seq,sha FROM segments WHERE camera=? ORDER BY id LIMIT 1", (cid,)
                    ).fetchone()
                if prior:
                    self.recorder.prior[cid] = tuple(prior)
                self.recorder.recover(cid)
                count = self.recorder.snapshot(cid)["segments"]
                if prior and count == 0:
                    raise ValueError("The archive is missing its previous media catalog")
                self.store.add_many(spec, self.recorder.iter_segments(cid))
                self._delivered[cid] = self.store.archive_cursor(cid)
                if self._delivered[cid] != count:
                    raise ValueError("Archive and delivery catalog do not agree")
                self._dirty[cid].clear()
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                self.unavailable.add(cid)
                self.store.deny(
                    cid, "Archive unavailable. Check files and restart Field Cameras.", disable=True
                )
        self.scheduler.ids = [cid for cid in self.cameras if cid not in self.unavailable]

    def _catch_up(self, cid, *, final=False):
        if cid in self.unavailable:
            return
        # The count comparison also recovers dropped callbacks. Do not advance
        # past a failed batch, even if later rows have already closed.
        if not self._dirty[cid].is_set() and self._delivered[cid] == self.recorder.snapshot(cid)["segments"]:
            return
        self._dirty[cid].clear()
        try:
            cursor = self.store.archive_cursor(cid)
            rows = self.recorder.iter_segments(cid, after=cursor)
            self.store.add_many(self.cameras[cid], rows if final else islice(rows, 128))
            self._delivered[cid] = self.store.archive_cursor(cid)
        except Exception:
            self._dirty[cid].set()
            raise

    def _shutdown_capture(self):
        self.recorder.close()
        for cid in self.cameras:
            try:
                self._catch_up(cid, final=True)
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                print(f"{cid} catalog delivery pending. Restart Field Cameras to reconcile.", file=sys.stderr)

    def _offline(self):
        try:
            self.store.offline()
        except (OSError, ValueError, sqlite3.Error):
            print("Field catalog unavailable during shutdown. The heartbeat will expire.", file=sys.stderr)

    def snapshot(self, cid, control, preview, free, *, body=None, summary=None):
        if body is None:
            body = self.recorder.snapshot(cid)
            body["sampled_at"] = time.time()
        if summary is None:
            summary = self.store.analysis(cid)
        if isinstance(getattr(self, "streams", None), Streams):
            body.update(self.streams.health(cid))
        body["catalog_pending_segments"] = max(0, body["segments"] - self._delivered[cid])
        enabled = bool(control["enabled"])
        worker = self.scheduler.status(cid)
        current = worker.pop("processing")
        worker_error = worker.pop("worker_error")
        summary.update(worker)
        state = (
            "processing"
            if current
            else "paused"
            if not enabled
            else "queued"
            if summary["pending"]
            else "waiting"
            if body["desired_running"]
            else "idle"
        )
        error = None
        if summary["failed"]:
            error = f"{summary['failed']} failed segments. Verify footage and restart analysis to retry."
        if enabled and summary["pending"] and worker_error:
            error = worker_error
        summary.update(enabled=enabled, state=state, error=error)
        if control["error"]:
            body.update(error=control["error"], state="error")
        elif body["catalog_pending_segments"] and not body.get("error"):
            body["error"] = "Catalog delivery pending. Retrying in archive order."
        return dict(
            body,
            analysis=summary,
            name=self.cameras[cid].name,
            preview=preview,
            free_bytes=free,
            until=control["until"] or None,
            shift_id=control.get("shift_id"),
            command={"request_id": control.get("request_id"), "action": control.get("action")},
        )

    def _deadline(self, cid, control, now, monotonic_now):
        # An accepted shift can be shortened by a forward clock step. Rolling
        # the wall clock back must never extend or revive its authorization.
        token = control.get("shift_id") or control["until"]
        old = self._deadlines.get(cid)
        allowed = min(self.config.shift_hours * 3600, max(0, control["until"] - now))
        deadline = monotonic_now + allowed
        if old and old[0] == token:
            deadline = min(deadline, old[1])
        self._deadlines[cid] = (token, deadline)
        return deadline

    def _deny(self, cid, control, reason, *, disable=False):
        self._denials[cid] = dict(
            reason=reason,
            disable=disable,
            if_shift=control.get("shift_id"),
            if_request_id=control.get("request_id"),
        )
        control.update(until=0, error=reason)
        if disable:
            control["enabled"] = 0

    def _flush_denials(self):
        for cid in list(self._denials):
            self.store.deny(cid, **self._denials[cid])
            del self._denials[cid]

    def tick(self):
        try:
            self._tick()
        except (OSError, ValueError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
            # Every recorder also enforces its own monotonic deadline and
            # storage floor. Never close all recorders on a failed heartbeat.
            if not self._degraded:
                print(
                    f"Field control unavailable ({type(exc).__name__}). Capture deadlines remain active. Retrying.",
                    file=sys.stderr,
                    flush=True,
                )
            self._degraded = True

    def _tick(self):
        ready = self.streams.ready()
        self._flush_denials()
        from .hsr_schedule import tick as schedule_tick

        upcoming = set()
        schedule_message = schedule_tick(self.store, self.config, upcoming=upcoming)
        if self.config.capacity_profile:
            self.scheduler.upcoming = frozenset(upcoming)
        controls = self.store.wanted()
        now, clock = time.time(), time.monotonic()
        free = shutil.disk_usage(self.archive).free
        fits = free >= required_bytes(self.config, controls, now)
        previews = {}
        delivery_failed = set()
        messages = [schedule_message] if schedule_message else []

        def deliver(cid):
            try:
                self._catch_up(cid)
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                delivery_failed.add(cid)
                messages.append(f"{cid} catalog delivery pending. Retrying in archive order.")

        for cid, spec in self.cameras.items():
            control = controls[cid]
            previous = self._deadlines.get(cid)
            deadline = self._deadline(cid, control, now, clock)
            changed = previous and previous[0] != self._deadlines[cid][0]
            wanted = deadline > clock
            if not wanted and control["until"]:
                self._deny(cid, control, None)
            if cid in self.unavailable:
                reason = "Archive unavailable. Check files and restart Field Cameras."
                if wanted or control["enabled"] or not control["error"]:
                    self._deny(cid, control, reason, disable=True)
                previews[cid] = False
                continue
            if cid in self.stops and self.stops[cid].done():
                self.stops.pop(cid).result()
            if cid in self.active:
                state = self.recorder.snapshot(cid)
                if state["state"] in ("error", "storage_full") and not state["desired_running"]:
                    self.active.remove(cid)
                    self._deny(
                        cid,
                        control,
                        state["error"] or "Capture failed",
                        disable=control.get("action") == "record_analyze",
                    )
                elif not wanted or changed or not ready:
                    self.active.remove(cid)
                    reason = "relay_unavailable" if wanted and not changed and not ready else "stopped"
                    self.stops[cid] = self.pool.submit(self.recorder.stop, cid, reason=reason)
            elif wanted and ready and cid not in self.stops:
                if fits:
                    state = self.recorder.start(cid, shift_id=control.get("shift_id"), deadline=deadline)
                    if state["desired_running"]:
                        self.active.add(cid)
                else:
                    self._deny(
                        cid,
                        control,
                        "Insufficient free space for the requested recording window.",
                        disable=control.get("action") == "record_analyze",
                    )
            try:
                preview = self.streams.preview(spec, cid in self.active)
            except (OSError, subprocess.TimeoutExpired):
                preview = False
            previews[cid] = preview
            deliver(cid)
        self._flush_denials()
        # Start/stop and archive work can take substantially longer than sampling.
        # Sample the fleet together, then reconcile a commit racing the first pass
        # once. Keep actual failures visible until a later tick succeeds.
        captured = {}
        for cid in self.cameras:
            captured[cid] = self.recorder.snapshot(cid)
            captured[cid]["sampled_at"] = time.time()
        for cid, body in captured.items():
            if cid not in delivery_failed and self._delivered[cid] < body["segments"]:
                deliver(cid)
            body["catalog_delivery_failed"] = cid in delivery_failed
            if cid in delivery_failed and not body.get("error"):
                body["error"] = "Catalog delivery pending. Retrying in archive order."
        analyses = self.store.analysis_many(self.cameras)
        bodies = {
            cid: self.snapshot(cid, controls[cid], previews[cid], free, body=body, summary=analyses[cid])
            for cid, body in captured.items()
        }
        if not ready:
            messages.append("Private relay unavailable. Check the port and MediaMTX installation. Retrying.")
        if not self.scheduler.thread.is_alive():
            messages.append(
                "Analysis service stopped. Recording continues. Restart field service to resume analysis."
            )
        if self._degraded:
            messages.append("Field control recovered. Check capture gaps and pending deliveries.")
        self.store.publish(bodies, " ".join(messages) or None)
        self._degraded = False

    def run(self, stopping, stop_file=None):
        self.archive.mkdir(parents=True, exist_ok=True)
        with ExitStack() as stack:
            stack.enter_context(_lock(self.home))
            if stop_file:
                stop_file.unlink(missing_ok=True)
            self.store.initialize(self.config)
            # Short-lived connections otherwise close the last WAL handle
            # repeatedly, forcing a checkpoint and file churn on a busy HDD.
            # A fully consumed read holds no transaction. Normal durability,
            # automatic checkpoints and final close at shutdown stay intact.
            keepalive = stack.enter_context(self.store.db())
            keepalive.execute("SELECT 1 FROM service LIMIT 1").fetchall()
            stack.callback(self._offline)
            self.reconcile()
            self.store.busy_timeout = 0.15
            self.streams = Streams(self.home, self.config, self.ffmpeg)
            stack.callback(self.streams.close)
            self.pool = stack.enter_context(ThreadPoolExecutor(max_workers=len(self.cameras)))
            stack.callback(self.scheduler.close)
            stack.callback(self._shutdown_capture)
            self.scheduler.thread.start()
            stack.callback(self.scheduler.stopping.set)
            print(
                "Field service ready. Start recording explicitly in Live operations. Ctrl+C stops the service.",
                flush=True,
            )
            while not stopping.is_set() and not (stop_file and stop_file.is_file()):
                self.tick()
                stopping.wait(0.6)


def _check_overhead(config, root):
    """The owner may record independently of local or remote model availability."""
    cameras = [c.camera_id for c in config.cameras if c.scene_profile in OVERHEAD_PROFILES]
    if not cameras:
        return
    print("Overhead comparison enabled for " + ", ".join(cameras))
    if config.local_worker:
        try:
            from vision.field_overhead import verify, weights

            verify(weights(root))
        except (ImportError, OSError, ValueError):
            print(
                "Local overhead analysis unavailable. Run Install Optional Overhead Camera Detector "
                "(VisDrone) and verify its checksum before analysis. Recording is independent.",
                file=sys.stderr,
            )
        else:
            print("Local VisDrone overhead detector checksum verified.")
    if config.workers:
        print("Verify VisDrone separately on all remote workers before overhead analysis.")


def _watch_supervisor(stopping):
    """Only the supervising process holds the write end of this private pipe."""
    try:
        os.read(sys.stdin.fileno(), 1)
    except (OSError, ValueError, AttributeError):
        pass
    finally:
        # Explicit stop and EOF on supervisor loss use the normal archive drain.
        stopping.set()


def main():
    parser = argparse.ArgumentParser(description="Local field recording and shared analysis")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--stop", action="store_true")
    parser.add_argument("--supervised", action="store_true", help="Stop when the desktop recorder closes stdin")
    args = parser.parse_args()
    home = field_home(ROOT)
    flag = home / "field.stop"
    if args.stop:
        if home.is_dir() and home.resolve() == home:
            flag.touch(exist_ok=True)
        return 0
    try:
        config = load_config(home)
        if args.check:
            free, needed = check_capacity(config, home)
        for binary in (
            ".toolchain/mediamtx/mediamtx.exe",
            ".toolchain/ffmpeg/bin/ffmpeg.exe",
            ".toolchain/ffmpeg/bin/ffprobe.exe",
        ):
            if not (ROOT / binary).is_file():
                raise OSError("Missing media tools")
    except (OSError, ValueError):
        print(
            "Field cameras unavailable. Check data/field/cameras.json and local media tools. See docs/FIELD_CAMERAS.md.",
            file=sys.stderr,
        )
        return 1
    print(f"{len(config.cameras)} field cameras configured, {config.shift_hours:g} h window.")
    if args.check:
        print(
            f"All cameras require {needed / 1024**3:.1f} GiB including reserve. Archive volume has {free / 1024**3:.1f} GiB free."
        )
        if free < needed:
            print(
                "Insufficient space for all cameras. Select a larger archive or request a shorter shift.",
                file=sys.stderr,
            )
        prerequisites = [
            environment_python(Path("vision-openvino/.venv")).as_posix(),
            environment_python(Path(".toolchain/uvh26/.venv")).as_posix(),
            ".toolchain/studio-uvh26-runtime.json",
            "models/active-model.json",
            "models/weights/yolov8n.onnx",
        ]
        missing = [item for item in prerequisites if not (ROOT / item).is_file()]
        if missing:
            print("Recording only. Missing analysis files: " + ", ".join(missing), file=sys.stderr)
        _check_overhead(config, ROOT)
        print("No network connections or model loads made. Use a short pilot to verify live streams and GPU.")
        return int(free < needed)
    stopping = Event()
    signal.signal(signal.SIGINT, lambda *_: stopping.set())
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    if args.supervised:
        Thread(target=_watch_supervisor, args=(stopping,), daemon=True).start()
    try:
        FieldService(home, config).run(stopping, flag)
    except (ValueError, RuntimeError, OSError, sqlite3.Error):
        print(
            "Field service stopped. Check exclusive ownership, approved archive and camera identities.",
            file=sys.stderr,
        )
        return 1
    return 0
