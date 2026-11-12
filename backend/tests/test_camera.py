from __future__ import annotations

import queue
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

from traffic_api.camera import CameraSupervisor


_END = object()


class FakeStream:
    def __init__(self) -> None:
        self._lines: queue.Queue[object] = queue.Queue()

    def __iter__(self) -> FakeStream:
        return self

    def __next__(self) -> str:
        item = self._lines.get()
        if item is _END:
            raise StopIteration
        return str(item)

    def put(self, line: str) -> None:
        self._lines.put(line)

    def finish(self) -> None:
        self._lines.put(_END)


class FakeProcess:
    _next_pid = 2000

    def __init__(self) -> None:
        self.pid = FakeProcess._next_pid
        FakeProcess._next_pid += 1
        self.stdout = FakeStream()
        self.stderr = FakeStream()
        self.returncode: int | None = None
        self.terminated = False
        self.killed = False
        self.terminate_entered = threading.Event()
        self.release_terminate: threading.Event | None = None

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            raise TimeoutError("fake process did not exit")
        return self.returncode

    def terminate(self) -> None:
        self.terminate_entered.set()
        if self.release_terminate is not None:
            self.release_terminate.wait(timeout=1.0)
        self.terminated = True
        self.returncode = 0
        self.stdout.finish()
        self.stderr.finish()

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9
        self.stdout.finish()
        self.stderr.finish()

    def emit_frame(self, frame_count: int) -> None:
        self.stdout.put(f"frame={frame_count}\n")

    def crash(self, returncode: int = 1) -> None:
        self.returncode = returncode
        self.stdout.finish()
        self.stderr.finish()


class FakeProcessFactory:
    def __init__(self) -> None:
        self.processes: list[FakeProcess] = []
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self._lock = threading.Lock()

    def __call__(self, args: list[str], **kwargs: Any) -> FakeProcess:
        process = FakeProcess()
        with self._lock:
            self.calls.append((args, kwargs))
            self.processes.append(process)
        return process


class FakeClock:
    def __init__(self) -> None:
        self.value = 0.0
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self.value

    def advance(self, seconds: float) -> None:
        with self._lock:
            self.value += seconds


class FakeJob:
    def __init__(self, process: FakeProcess) -> None:
        self.process = process
        self.closed = False

    def close(self) -> None:
        self.closed = True


class CameraSupervisorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.factory = FakeProcessFactory()
        self.jobs: list[FakeJob] = []
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def make_supervisor(self, **overrides: Any) -> CameraSupervisor:
        options: dict[str, Any] = {
            "name": "USB Video Device",
            "width": 1280,
            "height": 720,
            "fps": 30,
            "ffmpeg_path": "ffmpeg.exe",
            "publish_url": "rtsp://127.0.0.1:8554/alain-camera-01",
            "log_dir": Path(self.temp_dir.name) / "logs",
            "process_factory": self.factory,
            "job_factory": self.make_job,
            "clock": time.monotonic,
            "retry_initial_seconds": 0.04,
            "retry_max_seconds": 0.08,
            "startup_timeout_seconds": 0.5,
            "stale_timeout_seconds": 0.12,
            "healthy_reset_seconds": 0.1,
            "poll_interval_seconds": 0.01,
            "terminate_timeout_seconds": 0.02,
        }
        options.update(overrides)
        return CameraSupervisor(**options)

    def make_job(self, process: FakeProcess) -> FakeJob:
        job = FakeJob(process)
        self.jobs.append(job)
        return job

    @staticmethod
    def wait_for(predicate: Any, timeout: float = 1.5) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.005)
        return bool(predicate())

    def test_open_and_health_snapshot_do_not_start_capture(self) -> None:
        supervisor = self.make_supervisor()
        snapshot = supervisor.open()
        self.assertEqual(snapshot["state"], "stopped")
        self.assertFalse(snapshot["desired_running"])
        self.assertEqual(self.factory.processes, [])
        self.assertEqual(supervisor.snapshot()["pid"], None)
        supervisor.close()
        self.assertEqual(self.factory.processes, [])

    def test_start_is_idempotent_and_uses_safe_ffmpeg_arguments(self) -> None:
        supervisor = self.make_supervisor()
        try:
            supervisor.start()
            supervisor.start()
            self.assertTrue(self.wait_for(lambda: len(self.factory.processes) == 1))
            args, kwargs = self.factory.calls[0]
            self.assertFalse(kwargs["shell"])
            self.assertEqual(args[0], "ffmpeg.exe")
            self.assertIn("-progress", args)
            self.assertIn("pipe:1", args)
            self.assertEqual(args[args.index("-vcodec") + 1], "mjpeg")
            self.assertEqual(args[args.index("-rtbufsize") + 1], "128M")
            self.assertEqual(args[args.index("-g") + 1], "30")
            self.assertEqual(args[-1], "rtsp://127.0.0.1:8554/alain-camera-01")

            self.factory.processes[0].emit_frame(0)
            time.sleep(0.02)
            self.assertEqual(supervisor.snapshot()["state"], "starting")
            self.factory.processes[0].emit_frame(1)
            self.assertTrue(self.wait_for(lambda: supervisor.snapshot()["state"] == "streaming"))
            frame_at = supervisor.snapshot()["last_frame_at"]
            self.assertIsNotNone(frame_at)
            self.assertTrue(frame_at.endswith("Z"))
        finally:
            supervisor.close()

    def test_unexpected_process_exit_is_retried(self) -> None:
        supervisor = self.make_supervisor()
        try:
            supervisor.start()
            self.assertTrue(self.wait_for(lambda: len(self.factory.processes) == 1))
            self.factory.processes[0].crash(17)
            self.assertTrue(self.wait_for(lambda: len(self.factory.processes) >= 2))
            snapshot = supervisor.snapshot()
            self.assertTrue(snapshot["desired_running"])
            self.assertGreaterEqual(snapshot["restart_count"], 1)
        finally:
            supervisor.close()

    def test_startup_timeout_recovers_when_no_frame_arrives(self) -> None:
        supervisor = self.make_supervisor(clock=self.clock, startup_timeout_seconds=0.08)
        try:
            supervisor.start()
            self.assertTrue(self.wait_for(lambda: len(self.factory.processes) == 1))
            self.clock.advance(0.09)
            supervisor._wake.set()
            self.assertTrue(self.wait_for(lambda: supervisor.snapshot()["state"] == "recovering"))
            self.clock.advance(0.05)
            supervisor._wake.set()
            self.assertTrue(self.wait_for(lambda: len(self.factory.processes) >= 2))
            self.assertGreaterEqual(supervisor.snapshot()["restart_count"], 1)
        finally:
            supervisor.close()

    def test_capture_waits_for_relay_to_become_available(self) -> None:
        relay_ready = threading.Event()
        supervisor = self.make_supervisor(relay_available=relay_ready.is_set)
        try:
            supervisor.start()
            self.assertTrue(self.wait_for(lambda: supervisor.snapshot()["state"] == "recovering"))
            self.assertEqual(self.factory.processes, [])
            relay_ready.set()
            self.assertTrue(self.wait_for(lambda: len(self.factory.processes) == 1))
        finally:
            supervisor.close()

    def test_stale_frame_progress_is_restarted(self) -> None:
        supervisor = self.make_supervisor(clock=self.clock, stale_timeout_seconds=0.08)
        try:
            supervisor.start()
            self.assertTrue(self.wait_for(lambda: len(self.factory.processes) == 1))
            self.factory.processes[0].emit_frame(1)
            self.assertTrue(self.wait_for(lambda: supervisor.snapshot()["state"] == "streaming"))
            self.clock.advance(0.09)
            supervisor._wake.set()
            self.assertTrue(self.wait_for(lambda: supervisor.snapshot()["state"] == "recovering"))
            self.clock.advance(0.05)
            supervisor._wake.set()
            self.assertTrue(self.wait_for(lambda: len(self.factory.processes) >= 2))
            self.assertGreaterEqual(supervisor.snapshot()["restart_count"], 1)
        finally:
            supervisor.close()

    def test_stop_cancels_retry_and_does_not_respawn(self) -> None:
        relay_ready = threading.Event()
        supervisor = self.make_supervisor(relay_available=relay_ready.is_set)
        try:
            supervisor.start()
            self.assertTrue(self.wait_for(lambda: supervisor.snapshot()["state"] == "recovering"))
            self.assertIsNotNone(supervisor.snapshot()["next_retry_at"])
            supervisor.stop()
            relay_ready.set()
            time.sleep(0.12)
            snapshot = supervisor.snapshot()
            self.assertFalse(snapshot["desired_running"])
            self.assertEqual(snapshot["state"], "stopped")
            self.assertIsNone(snapshot["next_retry_at"])
            self.assertEqual(self.factory.processes, [])
        finally:
            supervisor.close()

    def test_stop_wins_against_a_relay_check_already_in_progress(self) -> None:
        entered_relay_check = threading.Event()
        release_relay_check = threading.Event()

        def relay_check() -> bool:
            entered_relay_check.set()
            release_relay_check.wait(timeout=1.0)
            return True

        supervisor = self.make_supervisor(relay_available=relay_check)
        try:
            supervisor.start()
            self.assertTrue(entered_relay_check.wait(timeout=1.0))
            supervisor.stop()
            release_relay_check.set()
            time.sleep(0.05)
            self.assertEqual(self.factory.processes, [])
            self.assertEqual(supervisor.snapshot()["state"], "stopped")
        finally:
            release_relay_check.set()
            supervisor.close()

    def test_start_waits_until_stop_finishes_terminating_old_process(self) -> None:
        supervisor = self.make_supervisor()
        try:
            supervisor.start()
            self.assertTrue(self.wait_for(lambda: len(self.factory.processes) == 1))
            old_process = self.factory.processes[0]
            old_process.release_terminate = threading.Event()

            stop_thread = threading.Thread(target=supervisor.stop)
            stop_thread.start()
            self.assertTrue(old_process.terminate_entered.wait(timeout=1.0))

            start_thread = threading.Thread(target=supervisor.start)
            start_thread.start()
            time.sleep(0.03)
            self.assertEqual(len(self.factory.processes), 1)

            old_process.release_terminate.set()
            stop_thread.join(timeout=1.0)
            start_thread.join(timeout=1.0)
            self.assertFalse(stop_thread.is_alive())
            self.assertFalse(start_thread.is_alive())
            self.assertTrue(self.wait_for(lambda: len(self.factory.processes) >= 2))
            self.assertTrue(old_process.terminated)
        finally:
            if self.factory.processes:
                process = self.factory.processes[0]
                if process.release_terminate is not None:
                    process.release_terminate.set()
            supervisor.close()

    def test_job_assignment_failure_terminates_unmanaged_child_before_retry(self) -> None:
        def failed_job_assignment(_process: FakeProcess) -> FakeJob:
            raise OSError("job assignment failed")

        supervisor = self.make_supervisor(job_factory=failed_job_assignment)
        try:
            supervisor.start()
            self.assertTrue(self.wait_for(lambda: len(self.factory.processes) >= 1))
            self.assertTrue(self.wait_for(lambda: self.factory.processes[0].terminated))
            self.assertTrue(self.wait_for(lambda: supervisor.snapshot()["state"] == "recovering"))
            self.assertGreaterEqual(supervisor.snapshot()["restart_count"], 1)
        finally:
            supervisor.close()

    def test_restart_terminates_old_owned_process_before_relaunch(self) -> None:
        supervisor = self.make_supervisor()
        try:
            supervisor.start()
            self.assertTrue(self.wait_for(lambda: len(self.factory.processes) == 1))
            old_process = self.factory.processes[0]
            supervisor.restart()
            self.assertTrue(self.wait_for(lambda: len(self.factory.processes) >= 2))
            self.assertTrue(old_process.terminated)
            self.assertTrue(self.jobs[0].closed)
            self.assertTrue(supervisor.snapshot()["desired_running"])
        finally:
            supervisor.close()


if __name__ == "__main__":
    unittest.main()
