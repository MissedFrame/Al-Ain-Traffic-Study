"""Opt-in live UVH-26 estimates. Camera tracking never waits for inference."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import subprocess
import threading
from time import perf_counter

from study_classification.recording_uvh26 import UVH26_MODEL, uvh26_review_flag
from study_classification.recording_visual_classification import MOTOR_LABELS
from study_classification.uvh26_matching import classify_track, match_frame, matching_policy
from study_classification.uvh26_revised import REVISED_POLICY
from vision.live_uvh_child import MAX_FRAME_BYTES


ARCHIVED_POLICY_ID = 'uvh26_live_query_aware_v1'
LEGACY_POLICY_ID = 'uvh26_live_query_aware_v2'
POLICY_ID = 'uvh26_live_query_aware_v3'
MAX_VIEWS = 128
MAX_TRACKS = 2048
MAX_WAIT_S = .3
EXPIRE_US = 3_000_000
MATCHING = matching_policy()


def policy_sha256(hz, policy_id=POLICY_ID):
    policy = dict(policy_id=policy_id, hz=hz, matching=MATCHING, query_aware=True,
                  max_views=MAX_VIEWS, expire_us=EXPIRE_US, queue_deadline_ms=round(MAX_WAIT_S * 1000))
    if policy_id in (LEGACY_POLICY_ID, POLICY_ID):
        policy['endpoint'] = 'extend_same_class_if_short_v1'
    if policy_id == POLICY_ID:
        policy['same_query_dominance'] = REVISED_POLICY
    return sha256(json.dumps(policy, sort_keys=True, separators=(',', ':')).encode('ascii')).hexdigest()


@dataclass
class _Frame:
    generation: int
    epoch: str
    frame_id: int
    elapsed_us: int
    admitted: float
    objects: dict
    pixels: bytes
    height: int
    width: int
    disagreements: frozenset[int] = frozenset()
    non_heavy: frozenset[int] = frozenset()
    deferred_from: int | None = None


@dataclass
class _Track:
    first_us: int
    last_us: int
    frame_id: int
    views: deque = field(default_factory=lambda: deque(maxlen=MAX_VIEWS))
    decision: tuple | None = None
    support: int = 0
    endpoint: tuple | None = None

    def classify(self, stamp, match):
        if match is not None:
            if not self.views or stamp - self.views[-1][0] >= MATCHING['min_view_separation_us']:
                self.views.append((stamp, match))
                self.endpoint = None
            elif match.study_class and match.study_class == self.views[-1][1].study_class:
                self.endpoint = (stamp, match)
        return self.evidence()[0]

    def evidence(self):
        independent = self.views
        outcome = classify_track(self.views)
        if self.endpoint and outcome['reason'] == 'insufficient_support_span':
            # A later observation of the same class can extend the last
            # independent view. Keep its original time for future admission
            # so this cannot discard a later dissenting independent vote.
            independent = list(self.views)
            independent[-1] = self.endpoint
            outcome = classify_track(independent)
        return outcome, independent

    def advance(self, frame, label, match):
        self.last_us, self.frame_id = frame.elapsed_us, frame.frame_id
        outcome = self.classify(self.last_us, match)
        label_out = outcome['study_class']
        flag = uvh26_review_flag(label, label_out)
        if flag:
            label_out = 'UNKNOWN'
        elif label_out == 'UNKNOWN' and self.last_us - self.first_us < MATCHING['min_support_span_us']:
            label_out = 'PENDING'
        self.support = outcome['supporting_views']
        decision = (label_out, flag or outcome['reason'])
        changed = decision != self.decision
        self.decision = decision
        return changed


class _Votes:
    """One consumer owns all evidence. No recovery pass or future observations."""

    def __init__(self, session_id):
        self.session_id = session_id
        self.tracks = {}
        self.revision = 0
        self.epoch = None

    def _row(self, key, track):
        self.revision += 1
        study_class, reason = track.decision
        return dict(track_id=f'{self.session_id}:{key}', revision=self.revision,
                    study_class=study_class, reason=reason, frame_id=track.frame_id,
                    epoch=self.epoch, supporting_views=track.support, elapsed_us=track.last_us)

    def clear(self):
        self.tracks.clear()

    def _finalize(self, key, track):
        """Optional review output is independent from the official revision stream."""

    def expire(self, now_us=None):
        updates = []
        for key, track in list(self.tracks.items()):
            if now_us is not None and now_us - track.last_us <= EXPIRE_US:
                continue
            del self.tracks[key]
            if track.decision[0] == 'PENDING':
                track.decision = ('UNKNOWN', track.decision[1])
                updates.append(self._row(key, track))
            self._finalize(key, track)
        return updates

    def _matches(self, frame, boxes, detections):
        return match_frame(boxes, detections)

    def score(self, frame, detections):
        if self.epoch != frame.epoch:
            self.clear()
            self.epoch = frame.epoch
        stamp = frame.elapsed_us
        updates = self.expire(stamp)
        # Other road users also compete for matches to avoid crediting a
        # detection to a nearby motor vehicle when its identity is ambiguous.
        boxes = {key: box for key, (_, box) in frame.objects.items()}
        matches = self._matches(frame, boxes, detections)
        for key, (label, _) in frame.objects.items():
            if label not in MOTOR_LABELS:
                continue
            if key not in self.tracks:
                if len(self.tracks) >= MAX_TRACKS:
                    raise OverflowError('Live evidence capacity exceeded')
                self.tracks[key] = _Track(stamp, stamp, frame.frame_id)
            track = self.tracks[key]
            if track.advance(frame, label, matches.get(key)):
                updates.append(self._row(key, track))
        return updates


class DelayDetector:
    """Test-only overload simulator. Cannot produce class predictions."""

    def __init__(self, delay_ms):
        if type(delay_ms) is not int or not 0 <= delay_ms <= 10_000:
            raise ValueError('Invalid simulated inference delay')
        self.delay = delay_ms / 1000
        self.cancel = threading.Event()

    def start(self):
        pass

    def predict(self, frame):
        if self.cancel.wait(timeout=self.delay):
            raise InterruptedError
        return []

    def abort(self):
        self.cancel.set()

    close = abort


class _Cuda:
    """Exactly one request in flight over private pipes, framed by native frame ID."""

    startup_timeout = 240

    def __init__(self, root, *, review=False, legacy=False):
        self.root = root
        self.review = review
        self.legacy = legacy
        self.process = self.job = None
        self.deadline = math.inf
        self.done = threading.Event()

    def _watch(self):
        while not self.done.wait(.25):
            if perf_counter() > self.deadline:
                self.abort()
                return

    def start(self):
        self.launch()
        self.wait_ready()

    def launch(self):
        """Start the child with its own GPU environment and a bounded watchdog."""
        from backend.src.traffic_api.process_job import ProcessJob
        from backend.src.traffic_api.python_runtime import environment_python, python_command

        runtime = self.root / '.toolchain'
        receipt = json.loads((runtime / 'studio-uvh26-runtime.json').read_bytes())
        if receipt != {'schema_version': 1, 'device': 'cuda'} or type(receipt['schema_version']) is not int:
            raise RuntimeError('Provision the UVH-26 CUDA profile first')
        python = environment_python(runtime / 'uvh26/.venv')
        cmd = python_command(python, ['-m', 'vision.live_uvh_child'])
        if self.review:
            cmd.append('--review')
        elif self.legacy:
            cmd.append('--legacy-matching')
        env = dict(os.environ, CUDA_VISIBLE_DEVICES='0', OMP_NUM_THREADS='1', MKL_NUM_THREADS='1',
                   HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1')
        self.process = subprocess.Popen(cmd, cwd=self.root, env=env, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        self.job = ProcessJob(self.process)
        # A cold Torch import plus model initialization exceeded 170 s on the
        # field host. Only the initial handshake gets this budget. Predict
        # retains its five-second deadline and the job closes on cancellation.
        self.deadline = perf_counter() + self.startup_timeout
        threading.Thread(target=self._watch, daemon=True, name='uvh-watchdog').start()

    def wait_ready(self):
        """Do not admit work until the child confirms its exclusive reservation."""
        status = self.process.stdout.readline(64).rstrip(b'\r\n')
        if status == b'busy':
            raise BlockingIOError('GPU in use')
        if status != b'ready':
            raise RuntimeError('UVH-26 GPU unavailable')
        self.deadline = math.inf

    def predict(self, frame):
        self.deadline = perf_counter() + 5
        writer = self.process.stdin
        writer.write(json.dumps([frame.frame_id, frame.height, frame.width]).encode('ascii') + b'\n')
        writer.write(frame.pixels)
        writer.flush()
        sequence, detections = json.loads(self.process.stdout.readline(128 * 1024))
        if sequence != frame.frame_id:
            raise ValueError('Stale UVH-26 response')
        self.deadline = math.inf
        return detections

    def abort(self):
        if self.process is not None and self.process.poll() is None:
            self.process.kill()

    def close(self):
        self.done.set()
        try:
            if self.process is not None:
                self.abort()
                self.process.wait(timeout=1)
                self.process.stdout.close()
                try:
                    self.process.stdin.close()
                except BrokenPipeError:
                    pass
        finally:
            if self.job is not None:
                self.job.close()


class LiveUVH:
    """Single producer, single consumer. One replaceable pending source frame."""

    def __init__(self, root, session_id, emit, *, hz=10, detector=None, simulate_live=False):
        if type(hz) is not int or hz not in (5, 10):
            raise ValueError('Live UVH-26 supports 5 or 10 Hz')
        self.session_id, self.emit, self.hz = session_id, emit, hz
        self.ready = threading.Event()
        self.finished = threading.Event()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, daemon=True, name='live-uvh')
        self._review_path = os.environ.get('TRAFFIC_UVH_REVIEW_PATH') if detector is None else None
        self._compare = bool(simulate_live and self._review_path
                             and os.environ.get('TRAFFIC_COMPARE_UVH') == '1')
        # A replay can explicitly benchmark v2. A real camera never inherits
        # the historical matcher, even when started from the same terminal.
        self._legacy = bool(simulate_live and detector is None
                            and os.environ.get('TRAFFIC_UVH_LEGACY_MATCHING') == '1')
        self._evidence_review = bool(simulate_live and self._review_path
                                     and os.environ.get('TRAFFIC_EVIDENCE_REVIEW') == '1')
        if self._evidence_review and (self._legacy or self._compare):
            raise ValueError('Evidence review cannot mix replay policies')
        self._sampler = None
        if self._evidence_review:
            if hz != 10:
                raise ValueError('Evidence review requires 10 Hz')
            from vision.review_sampler import ReviewSampler
            self._sampler = ReviewSampler()
        self._root = Path(root)
        self._detector = detector if detector is not None else _Cuda(
            self._root, review=bool(self._review_path) and not self._evidence_review, legacy=self._legacy)
        self._votes = _Votes(session_id)
        self._pending = None
        self._generation = 0
        self._epoch = self._last_bin = None
        self._stamp = -1
        self._policy_id = LEGACY_POLICY_ID if self._legacy else POLICY_ID
        if detector is not None:
            self._policy_id = 'uvh26_delay_test_v1'
        self._model_sha = UVH26_MODEL['checkpoint_sha256'] if detector is None else '0'*64
        self._digest = policy_sha256(hz, self._policy_id)
        self.metrics = dict(hz=hz, sampled=0, scored=0, dropped=0, untimed=0, errors=0,
                            latency_ms=0, queue_ms=0, load_ms=0, scored_hz=0.)

    def start(self):
        self._thread.start()

    def _send(self, state, rows=(), *, error=None, sample=None):
        for offset in range(0, max(1, len(rows)), 50):
            self.emit(dict(type='live_uvh', session_id=self.session_id, state=state,
                           policy_id=self._policy_id, policy_sha256=self._digest,
                           model_sha256=self._model_sha, **({'error': error} if error else {}),
                           updates=list(rows[offset:offset+50]), metrics=self.metrics.copy(),
                           **({'review_sample': [sample.frame_id, sample.deferred_from]}
                              if self._sampler and sample is not None and offset == 0 else {})))

    def _reset(self, epoch):
        self._generation += 1
        self._epoch, self._stamp, self._last_bin = epoch, -1, None
        if self._sampler:
            self._sampler = type(self._sampler)()
        if self._pending is not None:
            self.metrics['dropped'] += 1
            self._pending = None
        self._wake.set()

    def submit_frame(self, bgr, metadata):
        if self._stop.is_set() or self.finished.is_set() or metadata.get('session_id') != self.session_id:
            return
        if not self._lock.acquire(blocking=False):
            self.metrics['dropped'] += 1
            return
        try:
            source = metadata.get('source_time') or {}
            epoch = source.get('epoch')
            relative = source.get('relative_seconds')
            if (not isinstance(epoch, str) or not epoch or type(relative) not in (float, int)
                    or not math.isfinite(relative) or relative < 0):
                self._reset(None)
                self.metrics['untimed'] += 1
                return
            stamp = round(relative * 1_000_000)
            if epoch != self._epoch:
                self._reset(epoch)
            if stamp <= self._stamp:
                self._reset(None)
                self.metrics['untimed'] += 1
                return
            self._stamp = stamp
            bucket = stamp * self.hz // 1_000_000
            if bucket == self._last_bin and not self._sampler:
                return
            objects = {}
            disagreements = set()
            non_heavy = set()
            for obj in metadata['objects']:
                if obj.get('confirmed') is not True or obj.get('observed') is not True:
                    continue
                session, _, key = obj['track_id'].rpartition(':')
                box = tuple(obj['box'])
                if session == self.session_id and box[0] < box[2] and box[1] < box[3]:
                    objects[int(key)] = obj['label'], box
                    if self._evidence_review and obj.get('detector_label') not in ('truck','bus'):
                        non_heavy.add(int(key))
                    if (self._review_path and obj.get('detector_label')
                            and obj['label'] != obj['detector_label']):
                        disagreements.add(int(key))
            replace_id = None
            if self._sampler:
                waiting = self._sampler.deadline is not None
                take, replace_id = self._sampler.observe(stamp, objects, bucket == self._last_bin,
                                                          self._pending, perf_counter())
                if waiting:
                    self._wake.set()
                if not take:
                    return
            elif not any(label in MOTOR_LABELS for label, _ in objects.values()):
                return
            self._last_bin = bucket
            if replace_id is None:
                self.metrics['sampled'] += 1
            if (not self.ready.is_set() or bgr.nbytes > MAX_FRAME_BYTES or bgr.dtype.name != 'uint8'
                    or bgr.shape != (metadata['height'], metadata['width'], 3)):
                if self._sampler:
                    self._sampler.release()
                if replace_id is None:
                    self.metrics['dropped'] += 1
                return
            admitted = self._pending.admitted if replace_id is not None else perf_counter()
            if self._pending is not None and replace_id is None:
                self.metrics['dropped'] += 1
                self._pending = None
            if self._sampler and self._sampler.deadline is not None:
                replace_id = metadata['frame_id']
            self._pending = _Frame(self._generation, epoch, metadata['frame_id'], stamp, admitted,
                                   objects, bgr.tobytes(), *bgr.shape[:2], frozenset(disagreements),
                                   frozenset(non_heavy), replace_id)
            self._wake.set()
        except Exception:
            self.metrics['errors'] += 1
        finally:
            self._lock.release()

    def _run(self):
        stream = None
        try:
            self._send('warming')
            if self._review_path:
                from vision.live_uvh_review import ReviewVotes, open_review
                stream = open_review(self._root, self._review_path)
                if self._evidence_review:
                    from vision.evidence_votes import EvidenceVotes
                    self._votes = EvidenceVotes(self.session_id, stream, hz=self.hz)
                else:
                    self._votes = ReviewVotes(self.session_id, stream, hz=self.hz, adaptive=self._compare,
                                              legacy=self._legacy)
            started = perf_counter()
            self._detector.start()
            self.metrics['load_ms'] = round((perf_counter() - started) * 1000)
            self.ready.set()
            self._send('running')
            self._consume()
            rows = self._votes.expire()
            if stream is not None:
                stream.close()
            self._send('stopped', rows)
        except Exception as exc:
            self.metrics['errors'] += 1
            reason = 'inference_failed' if self.ready.is_set() else 'startup_failed'
            if isinstance(exc, BlockingIOError):
                reason = 'gpu_busy'
            elif isinstance(exc, FileNotFoundError):
                reason = 'runtime_missing'
            try:
                self._send('unavailable', error=reason)
            except OSError:
                pass  # The supervisor has already gone away.
        finally:
            self._stop.set()
            try:
                if stream is not None and not stream.closed:
                    stream.close()
            finally:
                self._finish()

    def _finish(self):
        try:
            self._detector.close()
        finally:
            self._pending = None
            self.finished.set()

    def _consume(self):
        generation = previous_dropped = 0
        completions = deque(maxlen=24)
        last_status = perf_counter()
        timeout = .25
        while True:
            self._wake.wait(timeout)
            with self._lock:
                self._wake.clear()
                timeout = .25
                if self._sampler and self._pending is not None:
                    delay = self._sampler.remaining(perf_counter())
                    if delay and not self._stop.is_set():
                        timeout = delay
                        continue
                    self._sampler.release()
                frame, self._pending = self._pending, None
                if generation != self._generation:
                    self._votes.clear()
                    generation = self._generation
                    completions.clear()
                now_us = self._stamp
            if frame is None:
                if self._stop.is_set():
                    return
                ended = self._votes.expire(now_us)
                now = perf_counter()
                if ended or now - last_status >= 1:
                    if not completions or now - completions[-1] >= 1:
                        completions.clear()
                        self.metrics.update(scored_hz=0., latency_ms=0, queue_ms=0)
                    degraded = self.metrics['dropped'] > previous_dropped or now_us < 0
                    self._send('degraded' if degraded else 'running', ended)
                    last_status = now
                continue
            wait = perf_counter() - frame.admitted
            self.metrics['queue_ms'] = round(wait * 1000)
            if wait > MAX_WAIT_S:
                self.metrics['dropped'] += 1
                self._send('degraded')
                continue
            predictions = self._detector.predict(frame)
            if frame.generation != self._generation:
                self.metrics['dropped'] += 1
                continue
            rows = self._votes.score(frame, predictions)
            self.metrics['scored'] += 1
            now = last_status = perf_counter()
            completions.append(now)
            self.metrics['latency_ms'] = round((now - frame.admitted) * 1000)
            if len(completions) > 1 and now > completions[0]:
                self.metrics['scored_hz'] = round((len(completions)-1) / (now-completions[0]), 2)
            degraded = self.metrics['dropped'] > previous_dropped or self.metrics['latency_ms'] > 300
            previous_dropped = self.metrics['dropped']
            self._send('degraded' if degraded else 'running', rows, sample=frame)
            if self._stop.is_set() and self._pending is None:
                return

    def close(self):
        self._stop.set()
        self._wake.set()
        if self._thread.is_alive():
            self._thread.join(timeout=1.)
            if self._thread.is_alive():
                self._detector.abort()
                self._thread.join(timeout=1.)
