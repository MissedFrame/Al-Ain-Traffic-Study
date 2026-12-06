"""One owned CPU helper with bounded protocol I/O and independent cancellation.

No HTTP, camera, database or model initialization occurs in this module.
The caller injects a trusted, hash-pinned WorkerCommand/WorkerExecutor.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import io
import math
import queue
import re
import threading
import time
from typing import TYPE_CHECKING, Callable

from traffic_api.live_frame_protocol import (
    LiveProtocolError, canonical_json, encode_line, format_utc, parse_utc,
    read_bounded_line, sha256_json, validate_frame_response, validate_identity,
    validate_ready, validate_request, validate_reset,
)

if TYPE_CHECKING:
    from traffic_api.prototype_run_controller import WorkerCommand, WorkerExecutor

STDERR_BYTES = 16 * 1024 * 1024


class LiveFrameKernel:
    def __init__(self, *, command: WorkerCommand, executor: WorkerExecutor,
                 model_sha256: str, protocol_sha256: str,
                 utc_now: Callable[[], datetime] | None = None,
                 monotonic: Callable[[], float] | None = None):
        if not all(type(value) is str and re.fullmatch('[0-9a-f]{64}', value)
                   for value in (model_sha256, protocol_sha256)):
            raise LiveProtocolError('live_protocol_invalid')
        self._command, self._executor = command, executor
        self._model_sha, self._protocol_sha = model_sha256, protocol_sha256
        self._utc_now = utc_now or (lambda: datetime.now(timezone.utc))
        self._clock = monotonic or time.monotonic
        self._operation = threading.Lock()  # Never acquired by close().
        self._ownership = threading.Lock()  # Short assignments/snapshots only.
        self._cleanup = threading.Lock()
        self._cancel = threading.Event()
        self._spawn_done = threading.Event()
        self._inbox = queue.Queue(maxsize=2)
        self._outbox = queue.Queue(maxsize=1)
        self._child = None
        self._started = False
        self._failure = None
        self._identity = None
        self._ready = None
        self._sequence = 0
        self._media_time = None
        self._aspect = None
        self._frame_id = 0
        self._timestamp = None
        self._cached = None
        self._threads = []
        self._closers: dict[str, tuple[threading.Thread, threading.Event]] = {}
        self._close_result = None

    def _fail(self, code):
        with self._ownership:
            if self._failure is None and not self._cancel.is_set():
                self._failure = code
        self._cancel.set()

    def _check(self):
        with self._ownership:
            error = self._failure
        if error is not None:
            raise LiveProtocolError(error)
        if self._cancel.is_set():
            raise LiveProtocolError('live_kernel_closed')

    def _enter(self):
        if not self._operation.acquire(blocking=False):
            raise LiveProtocolError('live_kernel_busy')
        try:
            self._check()
        except BaseException:
            self._operation.release()
            raise

    def _wait_event(self, event, deadline):
        while not event.is_set():
            self._check()
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise LiveProtocolError('live_kernel_timeout')
            event.wait(min(.02, remaining))
        self._check()

    def _read(self, deadline):
        while True:
            self._check()
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise LiveProtocolError('live_kernel_timeout')
            try:
                result = self._inbox.get(timeout=min(.02, remaining))
                self._check()
                if result.get('type') == 'error':
                    raise LiveProtocolError('live_worker_failed')
                return result
            except queue.Empty:
                continue

    def _exchange(self, message, deadline):
        data = encode_line(message)
        complete, errors = threading.Event(), []
        self._check()
        try:
            self._outbox.put_nowait((data, complete, errors))
        except queue.Full:
            raise LiveProtocolError('live_worker_protocol') from None
        self._wait_event(complete, deadline)
        if errors:
            raise LiveProtocolError('live_worker_failed')
        return self._read(deadline)

    def _pump_stdout(self, child):
        try:
            while not self._cancel.is_set():
                message = read_bounded_line(child.stdout)
                if message is None:
                    if not self._cancel.is_set():
                        self._fail('live_worker_failed')
                    break
                try:
                    self._inbox.put_nowait(message)
                except queue.Full:
                    self._fail('live_worker_protocol')
                    break
        except Exception:
            self._fail('live_worker_protocol')

    def _pump_stderr(self, child):
        try:
            total = 0
            while not self._cancel.is_set():
                raw = child.stderr.read(64 * 1024)
                if not raw:
                    break
                total += len(raw.encode('utf-8')) if type(raw) is str else len(raw)
                if total > STDERR_BYTES:
                    self._fail('live_worker_failed')
                    break
        except Exception:
            self._fail('live_worker_failed')

    def _pump_stdin(self, child):
        while not self._cancel.is_set():
            try:
                data, complete, errors = self._outbox.get(timeout=.02)
            except queue.Empty:
                continue
            try:
                if self._cancel.is_set():
                    raise LiveProtocolError('live_kernel_closed')
                stream = child.stdin
                payload = data.decode('utf-8') if isinstance(stream, io.TextIOBase) or getattr(stream, 'encoding', None) else data
                written = stream.write(payload)
                if written is not None and written != len(payload):
                    raise OSError('partial protocol write')
                stream.flush()
            except Exception:
                errors.append(True)
                self._fail('live_worker_failed')
            finally:
                complete.set()

    def _spawn(self):
        try:
            child = self._executor.spawn(self._command)
            with self._ownership:
                self._child = child
            if any(getattr(child, key, None) is None for key in ('stdin', 'stdout', 'stderr')):
                raise LiveProtocolError('live_worker_failed')
            if not self._cancel.is_set():
                for target in (self._pump_stdout, self._pump_stderr, self._pump_stdin):
                    thread = threading.Thread(target=target, args=(child,), daemon=True)
                    # Retain even an unstarted thread if start() itself fails.
                    with self._ownership:
                        self._threads.append(thread)
                    thread.start()
        except Exception:
            self._fail('live_worker_failed')
        finally:
            self._spawn_done.set()
            if self._cancel.is_set():
                # A child returned after cancellation is still owned, never abandoned.
                self.close('startup_cancelled')

    def start(self, identity):
        self._enter()
        attempted = False
        try:
            current = validate_identity(identity)
            with self._ownership:
                if self._cancel.is_set():
                    raise LiveProtocolError(self._failure or 'live_kernel_closed')
                if self._started:
                    raise LiveProtocolError('live_kernel_not_ready')
                self._started = True
                attempted = True
            deadline = self._clock() + 60.0
            thread = threading.Thread(target=self._spawn, daemon=True)
            try:
                thread.start()
            except Exception:
                self._spawn_done.set()
                raise LiveProtocolError('live_worker_failed') from None
            self._wait_event(self._spawn_done, deadline)
            ready = validate_ready(self._read(deadline), model_sha256=self._model_sha,
                                   protocol_sha256=self._protocol_sha)
            response = self._exchange({'v': 1, 'type': 'reset', 'identity': current},
                                      min(deadline, self._clock() + 15.0))
            self._reset_ack(response, current)
            self._identity, self._ready = current, ready
            self._check()
            return deepcopy(ready)
        except BaseException as error:
            if attempted:
                self._fail(error.code if isinstance(error, LiveProtocolError) else 'live_worker_failed')
                self.close('startup_failed')
            raise
        finally:
            self._operation.release()

    @staticmethod
    def _reset_ack(response, identity):
        if (type(response) is not dict or set(response) != {'v', 'type', 'identity'} or
                type(response['v']) is not int or response['v'] != 1 or
                response['type'] != 'reset_ack' or response['identity'] != identity):
            raise LiveProtocolError('live_worker_protocol')
        validate_identity(response['identity'])

    def reset(self, identity):
        self._enter()
        dispatched = False
        try:
            if self._identity is None:
                raise LiveProtocolError('live_kernel_not_ready')
            candidate = validate_identity(identity)
            if (candidate['run_id'] == self._identity['run_id'] and
                    candidate['source_epoch'] != self._identity['source_epoch']):
                self._fail('live_source_conflict')
                self.close('source_changed')
                raise LiveProtocolError('live_source_conflict')
            current = validate_reset(self._identity, candidate)
            dispatched = True
            response = self._exchange({'v': 1, 'type': 'reset', 'identity': current}, self._clock() + 15.0)
            self._reset_ack(response, current)
            self._check()
            self._identity = current
            self._frame_id, self._timestamp, self._cached = 0, None, None
            # Deliberately retain sequence/media/aspect across a geometry reset.
            return deepcopy(response)
        except BaseException as error:
            if dispatched:
                self._fail(error.code if isinstance(error, LiveProtocolError) else 'live_worker_failed')
                self.close('reset_failed')
            raise
        finally:
            self._operation.release()

    def process(self, request):
        self._enter()
        dispatched = False
        try:
            if self._identity is None:
                raise LiveProtocolError('live_kernel_not_ready')
            current = validate_request(request)
            if any(current[key] != self._identity[key] for key in
                   ('run_id', 'segment_run_id', 'session_id', 'segment_revision')):
                raise LiveProtocolError('live_source_conflict')
            if current['source_epoch'] != self._identity['source_epoch']:
                self._fail('live_source_conflict')
                self.close('source_changed')
                raise LiveProtocolError('live_source_conflict')
            digest = sha256_json(current)
            if current['sequence'] == self._sequence and self._cached is not None:
                if digest != self._cached[0]:
                    raise LiveProtocolError('live_request_conflict')
                result = deepcopy(self._cached[1])
                result['reattached'] = True
                return result
            if current['sequence'] != self._sequence + 1:
                raise LiveProtocolError('live_sequence_conflict')
            divisor = math.gcd(current['source_width'], current['source_height'])
            aspect = (current['source_width'] // divisor, current['source_height'] // divisor)
            if ((self._media_time is not None and current['browser_media_time'] <= self._media_time) or
                    (self._aspect is not None and aspect != self._aspect)):
                self._fail('live_source_conflict')
                self.close('source_changed')
                raise LiveProtocolError('live_source_conflict')
            # Validation and hash/header inspection completed before the receive stamp.
            stamp = format_utc(self._utc_now())
            instant = parse_utc(stamp)
            if self._timestamp is not None and instant <= self._timestamp:
                self._fail('live_clock_nonmonotonic')
                self.close('clock_changed')
                raise LiveProtocolError('live_clock_nonmonotonic')
            number = self._frame_id + 1
            deadline = self._clock() + 15.0
            dispatched = True
            response = self._exchange({'v': 1, 'type': 'frame', 'identity': self._identity,
                'request': current, 'request_sha256': digest, 'frame_id': number,
                'timestamp': stamp, 'clock_basis': 'server_receive_utc'}, deadline)
            result = validate_frame_response(response, identity=self._identity, request=current,
                request_sha256=digest, frame_id=number, timestamp=stamp)
            self._check()
            self._sequence, self._media_time, self._aspect = current['sequence'], current['browser_media_time'], aspect
            self._frame_id, self._timestamp = number, instant
            self._cached = (digest, deepcopy(result))
            return result
        except BaseException as error:
            if dispatched:
                self._fail(error.code if isinstance(error, LiveProtocolError) else 'live_worker_failed')
                self.close('inference_failed')
            raise
        finally:
            self._operation.release()

    @staticmethod
    def _close_pipe(pipe, closed):
        try:
            pipe.close()
        except Exception:
            # A buffered Windows pipe can raise on flush yet close its handle.
            pass
        try:
            if pipe.closed is True:
                closed.set()
        except Exception:
            pass

    def _start_pipe_closers(self, child):
        for key in ('stdin', 'stdout', 'stderr'):
            pipe = getattr(child, key, None)
            if pipe is None:
                continue
            previous = self._closers.get(key)
            if previous is not None and (previous[0].is_alive() or previous[1].is_set()):
                continue
            closed = threading.Event()
            thread = threading.Thread(target=self._close_pipe, args=(pipe, closed), daemon=True)
            self._closers[key] = (thread, closed)
            thread.start()

    def close(self, reason):
        """Cancel immediately. Never acquire the startup/exchange operation lock."""
        self._cancel.set()
        if not self._cleanup.acquire(blocking=False):
            return {'completed': False, 'returncode': None, 'error_code': 'live_cleanup_in_progress'}
        try:
            if self._close_result is not None and self._close_result['completed']:
                return deepcopy(self._close_result)
            # Real monotonic also caps cleanup if a test/application clock stalls.
            deadline = time.monotonic() + 5.0
            with self._ownership:
                started = self._started
            while started and not self._spawn_done.is_set() and time.monotonic() < deadline:
                self._spawn_done.wait(min(.02, max(0, deadline - time.monotonic())))
            with self._ownership:
                spawn_settled = not started or self._spawn_done.is_set()
                child, threads = self._child, list(self._threads)
            error, returncode = None, None
            reaped = child is None
            if child is not None:
                try:
                    if child.poll() is None:
                        self._executor.request_stop(child)
                    returncode = self._executor.wait(child, min(.25, max(0, deadline - time.monotonic())))
                    if returncode is None:
                        if child.poll() is None:
                            self._executor.kill(child)
                        returncode = self._executor.wait(child, min(.5, max(0, deadline - time.monotonic())))
                    reaped = returncode is not None and child.poll() is not None
                    if reaped:
                        self._start_pipe_closers(child)
                except Exception:
                    error = 'live_cleanup_failed'
            threads.extend(thread for thread, _ in self._closers.values())
            for thread in threads:
                if thread.ident is not None and thread is not threading.current_thread():
                    thread.join(max(0, deadline - time.monotonic()))
            completed = (reaped and spawn_settled and
                         not any(thread.is_alive() for thread in threads) and
                         all(closed.is_set() for _, closed in self._closers.values()) and error is None)
            result = {'completed': completed, 'returncode': returncode,
                      'error_code': None if completed else (error or 'live_cleanup_incomplete')}
            self._close_result = result
            return deepcopy(result)
        except Exception:
            self._close_result = {'completed': False, 'returncode': None, 'error_code': 'live_cleanup_failed'}
            return deepcopy(self._close_result)
        finally:
            self._cleanup.release()
