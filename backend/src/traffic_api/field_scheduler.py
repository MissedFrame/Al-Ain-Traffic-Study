"""Ordered queue with sticky camera ownership and bounded per-node failure recovery."""

from __future__ import annotations

from collections import deque
import hashlib
import json
import logging
import os
from pathlib import Path
from queue import Empty, Queue
import re
import subprocess
import sqlite3
from threading import Event, Lock, Thread, RLock
from uuid import uuid4
from .field_transport import device_identity, packet, send_segment, signature, PROTOCOL, MAX_MESSAGE
import time

from .field_movements import survey_settings
from . import field_checkpoint
from .field_profile import DEFAULT_BATCH_SIZE, DEFAULT_COMPACT_PREPARE, DEFAULT_REQUESTS, OVERHEAD_PROFILES, inference_profile, scene_options
from .field_capacity import CapacityPlanner, active_capture, read_ahead
from .process_job import ProcessJob
from .python_runtime import environment_python, python_command


# A local Start analysis on an empty queue can reserve the two models once,
# before the operator starts the feeds. Never renew on an unchanged command.
PREPARE_SECONDS = 120


class InferenceProcess:
    def __init__(self, root, home, stopping, *, profile=None, target=None, pool=None, admit=None):
        profile = profile or dict(
            batch_size=DEFAULT_BATCH_SIZE, requests=DEFAULT_REQUESTS, crossing_review=False,
            compact_prepare=DEFAULT_COMPACT_PREPARE,
        )
        runtime = "vision-gpu" if profile.get("detector_backend") == "cuda" else "vision-openvino"
        self.target = target
        self.stopping = stopping
        self.messages = Queue()
        self.job = None
        if target:
            if target == "loopback":
                argv = python_command(
                    environment_python(root / runtime / ".venv"), [str(root / "scripts/field-node.py")]
                )
            else:
                argv = [
                    "ssh",
                    "-T",
                    "-oBatchMode=yes",
                    "-oStrictHostKeyChecking=yes",
                    "-oConnectTimeout=12",
                    "-oServerAliveInterval=10",
                    "-oServerAliveCountMax=3",
                    "-oClearAllForwardings=yes",
                    "-oForwardAgent=no",
                    target,
                    "alain-field-worker",
                ]
        else:
            args = [
                str(root / "vision/field_worker.py"),
                "--batch-size",
                str(profile["batch_size"]),
                "--requests",
                str(profile["requests"]),
            ]
            args.append("--compact-prepare" if profile.get("compact_prepare") else "--no-compact-prepare")
            if profile.get("detector_backend"):
                args.extend(("--detector-backend", profile["detector_backend"]))
            if profile["crossing_review"]:
                args.append("--crossing-review")
            argv = python_command(environment_python(root / runtime / ".venv"), args)
        env = dict(
            os.environ, PYTHONUTF8="1", YOLO_AUTOINSTALL="false", YOLO_CONFIG_DIR=str(home / "ultralytics")
        )
        with (home / "analysis.log").open("ab") as log:
            self.proc = subprocess.Popen(
                argv,
                cwd=root,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=log,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        try:
            self.job = ProcessJob(self.proc)
            self.reader = Thread(target=self._read, daemon=True, name="field-results")
            self.reader.start()
            hello = dict(revision=signature(root), profile=profile, protocol=PROTOCOL,
                         pool=pool or uuid4().hex) if target else {}
            self.revision = hello.get("revision")
            if target:
                self.proc.stdin.write(packet(hello))
                self.proc.stdin.flush()
                probe = self.receive(35)
                gpu = probe.pop("gpu", None)
                if probe != hello or not isinstance(gpu, str) or not re.fullmatch("[a-f0-9]{64}", gpu):
                    raise RuntimeError("Analysis device identity unavailable")
                if admit is not None:
                    admit(gpu)
                self.proc.stdin.write(packet(dict(admit=gpu)))
                self.proc.stdin.flush()
            # FieldCuda's startup budget plus controller imports and warmup.
            # Keep the remote handshake and live requests on their own limits.
            response = self.receive(180 if target else 600)
            if response.get("ready") is not True or any(response.get(k) != v for k, v in hello.items()):
                raise RuntimeError("Shared model unavailable")
        except BaseException:
            self.close()
            raise

    def _read(self):
        try:
            while data := self.proc.stdout.readline(MAX_MESSAGE + 1):
                if len(data) > MAX_MESSAGE or not data.endswith(b"\n"):
                    return
                self.messages.put(data)
        finally:
            self.messages.put(None)

    def receive(self, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end and not self.stopping.is_set():
            try:
                raw = self.messages.get(timeout=0.25)
            except Empty:
                continue
            if raw is None:
                raise RuntimeError("Analysis worker exited")
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise RuntimeError("Invalid field worker response")
            return result
        raise TimeoutError("Field worker timeout or shutdown")

    def predict(self, request):
        if self.target:
            nonce = uuid4().hex

            def transmit():
                try:
                    send_segment(self.proc.stdin, request, nonce)
                except Exception:
                    self.messages.put(None)

            # SSH can stop reading mid-upload. The receive deadline also bounds the upload.
            sender = Thread(target=transmit, daemon=True, name="field-send")
            self.uploading = True
            sender.start()
            response = self.receive(max(120, request["duration_seconds"] * 12))
            self.uploading = False
            if response.get("id") != nonce or response.get("sha256") != request["sha256"]:
                raise RuntimeError("Analysis job or digest mismatch")
            return response["result"]
        self.proc.stdin.write(packet(request))
        self.proc.stdin.flush()
        if request.get("recording_review"):
            return self.receive(max(900, request["duration_seconds"] * 30))
        return self.receive(max(120, request["duration_seconds"] * 12))

    def close(self):
        try:
            if (
                self.target
                and self.proc.poll() is None
                and (self.stopping.is_set() or getattr(self, "uploading", False))
            ):
                self.proc.kill()
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=4)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)
        finally:
            if self.job:
                self.job.close()
            self.proc.stdout.close()


class Scheduler:
    """One scheduling lane per process. The primary thread owns the lifetimes of its peers."""

    def __init__(self, root, store, config, *, factory=None, _owner=None, _node=None):
        self.root, self.store = root, store
        self.surveys = {s.camera_id: survey_settings(s.model_dump()) for s in config.cameras}
        self.scenes = {s.camera_id: scene_options(s.scene_profile) for s in config.cameras}
        self.profile = inference_profile(config)
        self.capacity_profile = config.capacity_profile
        self.defer_capture = config.defer_analysis_during_capture
        self.deferred = False
        self.recovering = False
        self.rejoining = False
        self.warm_spare = False
        self.dispatches = deque(maxlen=12)
        self.media_rates = deque(maxlen=12)
        self.prepare_tokens = {}
        self.prepare_until = 0.0
        self.recovered_segments = 0
        self.prefetch = None
        nodes = ([None] if config.local_worker else []) + config.workers
        node = nodes[0] if _owner is None else _node
        self.worker_id = node.worker_id if node else "local"
        self.target = node.ssh_alias if node else None
        self.overhead_blocked = set()
        if not self.target or self.target == "loopback":
            overhead = {cid for cid, scene in self.scenes.items()
                        if scene.get("scene_profile") in OVERHEAD_PROFILES}
            if overhead:
                # A missing optional model is a workstation issue. Keep the archive queued
                # for this camera while the other cameras continue using the standard detector.
                try:
                    from vision.field_overhead import verify, weights
                    verify(weights(root))
                except (ImportError, ValueError, OSError):
                    self.overhead_blocked = overhead
                    logging.warning("Overhead jobs suspended until VisDrone is installed and the recorder restarts.")
        self.factory = factory or self._create
        self.archive = config.archive_root(store.home)
        self.owner = _owner or self
        self.worker = self.current = self.message = None
        self.loading = False
        self.cooling = False
        self.failures = 0
        self.tripped = False
        self.last_use = 0.0
        self.cursor = 0
        self.stopping = _owner.stopping if _owner else Event()
        self.thread = Thread(target=self.run, daemon=True, name=f"field-{self.worker_id}")
        if _owner is None:
            self.ids = [s.camera_id for s in config.cameras]
            self.lock = RLock()
            self.assignments = {}
            self.pool = uuid4().hex
            self.device_claims = {}
            self.local_device = None
            self.local_probe = Lock()
            self.retry_probe_at = 0.0
            self.planner = CapacityPlanner()
            self.upcoming = frozenset()
            self.enabled = frozenset()
            self.leased = set()
            self.lanes = [self] + [
                Scheduler(root, store, config, factory=factory, _owner=self, _node=node) for node in nodes[1:]
            ]

    def _create(self, root, home, stopping):
        try:
            return InferenceProcess(root, home, stopping, profile=self.profile, target=self.target,
                                    pool=self.owner.pool, admit=self._admit)
        except BaseException:
            self._unclaim()
            raise

    def _admit(self, gpu):
        owner = self.owner
        # Reserve the local slot even if its model is still cold. Probing may
        # block on a driver, so do that outside the camera scheduling lock.
        if owner.target is None:
            with owner.local_probe:
                if owner.local_device is None:
                    # Bound a simultaneous startup to one local driver probe,
                    # even if that probe hangs until its timeout.
                    if owner.stopping.is_set() or time.monotonic() < owner.retry_probe_at:
                        raise RuntimeError("Local GPU inventory unavailable")
                    owner.retry_probe_at = time.monotonic() + 10
                    owner.local_device = device_identity(owner.pool)
        with owner.lock:
            if gpu == owner.local_device or gpu in owner.device_claims.values():
                raise RuntimeError("Duplicate GPU in the field worker pool")
            owner.device_claims[self] = gpu

    def _unclaim(self):
        with self.owner.lock:
            self.owner.device_claims.pop(self, None)

    def status(self, cid):
        with self.lock:
            lane = self.assignments.get(cid)
            blocked = all(w.tripped for w in self.lanes)
            fps = None
            if lane and lane.dispatches:
                frames = sum(frames for frames, _ in lane.dispatches)
                elapsed = sum(ms for _, ms in lane.dispatches)
                fps = round(1000 * frames / elapsed, 2)
            cost = None
            if lane and len(lane.media_rates) >= 3 and lane.worker and not (lane.cooling or lane.tripped):
                video = sum(seconds for seconds, _ in lane.media_rates)
                cost = round(sum(elapsed for _, elapsed in lane.media_rates) / video, 4)
            error = lane.message if lane else next((w.message for w in self.lanes if w.message), None)
            state = "cold"
            missing = cid in lane.overhead_blocked if lane else all(cid in w.overhead_blocked for w in self.lanes)
            if missing:
                state = "unavailable"
                error = "Overhead analysis queued. Install the verified VisDrone model and restart the recorder between shifts."
            elif blocked or (lane and (lane.cooling or lane.tripped)):
                state = "unavailable"
            elif lane:
                if lane.loading:
                    state = "warming"
                elif lane.recovering:
                    state = "recovering"
                elif lane.current:
                    state = "active"
                elif lane.worker:
                    state = "ready"
            return dict(
                capacity_profile=self.capacity_profile,
                recovered_segments=lane.recovered_segments if lane else 0,
                worker_state=state,
                processing=bool(lane and lane.current == cid),
                worker_error="All workers unavailable. Restart analysis to retry." if blocked else error,
                worker_message=("New analysis waits for recording to finish."
                                if self.deferred and cid in self.enabled else
                                "Loading shared detector and UVH-26." if lane and lane.loading else None),
                worker_id=lane.worker_id if lane else None,
                worker_mode="distributed" if any(w.target for w in self.lanes) else "local",
                worker_pool_size=len(self.lanes),
                worker_pool_online=sum(
                    w.worker is not None and not (w.cooling or w.tripped) for w in self.lanes
                ),
                worker_pool_unavailable=sum(w.cooling or w.tripped for w in self.lanes),
                worker_processing_fps=fps,
                worker_seconds_per_video_second=cost,
                worker_prepared=bool(lane and state == "ready" and lane.prepare_until > time.monotonic()
                                     and cid in lane.prepare_tokens),
                worker_camera_count=sum(self.assignments.get(c) is lane for c in self.enabled) if lane else 0,
                **{"compact_prepare": False, "detector_backend": "openvino", **self.profile},
                **self.scenes[cid],
            )

    def hold_for_recording(self, controls):
        # A record-only head also consumes disk bandwidth. Pause new work across
        # lanes without interrupting in-flight checkpoints or changing owner intent.
        if not self.defer_capture:
            return False
        now = time.time()
        return bool(self.owner.upcoming or any((row.get("until") or 0) > now for row in controls.values()))

    def _prepare_request(self, controls):
        """Consume explicit idle requests once, scoped to the local worker.

        No automatic GPU claim on boot, replay, record-only, deferred or remote
        setups. Receiving a clip cancels the idle reservation. The normal
        scheduler owns queued work, admission, retries and shutdown throughout.
        """
        if not self.capacity_profile or self.defer_capture or self.target or len(self.owner.lanes) != 1:
            return
        tokens = {
            cid: c["request_id"] for cid, c in controls.items()
            if cid in self.owner.ids and cid not in self.overhead_blocked
            and c["enabled"] and c.get("action") == "analyze" and c.get("request_id")
        }
        new_request = any(self.prepare_tokens.get(cid) != token for cid, token in tokens.items())
        self.prepare_tokens = tokens
        if not tokens or self.owner.upcoming or any(
            (c.get("until") or 0) > time.time() or (c["enabled"] and c.get("has_queued", True))
            for c in controls.values()
        ):
            self.prepare_until = 0.0
        elif new_request:
            # Start the bounded idle interval when the models are actually ready.
            self.prepare_until = time.monotonic() + PREPARE_SECONDS if self.worker else float("inf")

    def choose(self, controls):
        ids = self.owner.ids
        self.owner.enabled = frozenset(cid for cid in ids if controls[cid]["enabled"])
        self.deferred = self.hold_for_recording(controls)
        self._prepare_request(controls)
        if self.deferred:
            return None
        if self.capacity_profile:
            self.owner.planner.place(self.owner, controls)
            self.warm_spare = self.owner.planner.rejoin(self.owner, self, controls)
        for _ in ids:
            cid = ids[self.cursor % len(ids)]
            self.cursor = (self.cursor + 1) % len(ids)
            if cid in self.overhead_blocked or not controls[cid].get("has_queued", True):
                continue
            if controls[cid]["enabled"] and cid not in self.owner.leased:
                lane = self.owner.assignments.get(cid)
                if self.capacity_profile and lane is not self:
                    # Idle workers must not open a database connection per
                    # camera owned by a peer on every scheduler tick.
                    continue
                row = self.store.next_segment(cid)
                if not row:
                    continue
                if lane is None:
                    available = [w for w in self.owner.lanes
                                 if not w.tripped and not w.cooling and cid not in w.overhead_blocked]
                    if not available:
                        continue
                    lane = min(
                        available,
                        key=lambda w: sum(
                            v is w and controls.get(c, {}).get("enabled")
                            for c, v in self.owner.assignments.items()
                        ),
                    )
                    self.owner.assignments[cid] = lane
                if lane is self:
                    return row
        return None

    def analyze(self, row):
        cid = row["camera"]
        path = Path(row["path"])
        try:
            if (
                not path.is_relative_to(self.archive / cid)
                or path.resolve() != path
                or not path.is_file()
                or path.stat().st_nlink != 1
            ):
                self.store.finish(row, error="Archived segment unavailable")
                return
            with path.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != row["sha"]:
                    self.store.finish(row, error="Archive checksum changed")
                    return
        except OSError:
            self.store.finish(row, error="Could not read archived segment")
            return
        self.message = None
        if self.worker is None:
            self.loading = True
            try:
                self.worker = self.factory(self.root, self.store.home, self.stopping)
            finally:
                self.loading = False
        predecessor = self.store.previous(cid, row.get("archive_id") or row.get("id", 1))
        prior = json.loads(predecessor["result"]) if predecessor else {}
        expected_profile = {**self.profile, **self.scenes[cid]}
        force_break = bool(
            row.get("discontinuity")
            or (
                predecessor
                and (
                    predecessor["shift_id"] != row.get("shift_id")
                    or prior.get("worker_id", self.worker_id) != self.worker_id
                )
            )
        )
        restore = None
        options = {}
        mode = None
        if (self.store.home / "import.json").is_file():
            from .desktop_import import _read
            metadata = _read(self.store.home)
            mode = metadata.get("analysis_mode")
            if mode:
                if self.target or row["seq"] != 0 or predecessor or metadata["media_sha256"] != row["sha"]:
                    raise ValueError("Automatic review requires the original local recording")
                options["recording_review"] = mode
        if self.capacity_profile and not mode:
            # A restarted process with the same worker ID has lost its state
            # just as a different worker has. Track resident cursors by process.
            if getattr(self, "_checkpoint_worker", None) is not self.worker:
                self._checkpoint_worker = self.worker
                self._resident_tips = {}
            options["checkpoint_enabled"] = True
            if field_checkpoint.contiguous(predecessor, row):
                if prior.get("recovery") and prior.get("profile") == expected_profile:
                    if self._resident_tips.get(cid) != predecessor["id"]:
                        restore = field_checkpoint.load(self.store, predecessor, prior)
                        if restore is not None:
                            options["restore_checkpoint"] = restore
                            self.recovering = True
                        force_break = restore is None
                else:
                    # No compatible checkpoint was announced by the old profile.
                    force_break = True
        began = time.monotonic()
        survey = self.surveys[cid]
        result = self.worker.predict(
            dict(
                camera_id=cid,
                epoch=row["epoch"],
                sequence=row["seq"],
                duration_seconds=row["seconds"],
                started_at=row.get("started"),
                discontinuity=force_break,
                source_pts_discontinuity=bool(row.get("source_pts_discontinuity")),
                path=str(path),
                sha256=row["sha"],
                line=json.loads(row["line"]),
                **survey,
                **self.scenes[cid],
                **options,
            )
        )
        if not isinstance(result, dict):
            raise RuntimeError("Invalid worker response")
        if "error" in result:
            if restore is not None:
                # A changed worker build or incompatible snapshot can reject
                # state before reading media. Keep the original segment queued.
                raise RuntimeError("Checkpoint recovery rejected. Verify the worker version and field catalog.")
            if result.get("retryable") is not False:
                raise RuntimeError("Transient analysis failure")

            self.store.finish(row, error="Unable to analyze this segment. Verify media and retry.")
            return
        continuing = prior.get("session_id") == result["session_id"]
        if restore is not None and (not continuing or result.get("session_break")):
            raise RuntimeError("Replacement worker failed to resume the saved tracking session")
        if (
            result.get("camera_id") != cid
            or result.get("automatic_review", {}).get("mode") != mode
            or result.get("epoch") != row["epoch"]
            or result.get("sequence") != row["seq"]
            or result.get("movement_config") != survey.get("movement")
            or any(result.get(k) != v for k, v in survey.items() if k != "movement")
            or (
                "movement" in survey
                and not all(
                    k in result for k in ("movements", "gate_events", "movement_quality", "movement_counts")
                )
            )
            or (
                continuing
                and (
                    force_break
                    or predecessor["epoch"] != row["epoch"]
                    or predecessor["seq"] + 1 != row["seq"]
                )
            )
            or result.get("profile", self.profile) != expected_profile
            or (
                self.target
                and isinstance(self.worker, InferenceProcess)
                and (
                    result.get("profile") != expected_profile
                    or result.get("software_sha256") != self.worker.revision
                )
            )
            or not result["session_id"]
            or result["frames"] <= 0
            or result["uvh_samples"] < 0
            or result.get("session_frames")
            != result["frames"] + (prior["session_frames"] if continuing else 0)
            or sum(result["counts"].values()) != result["tracks"]
            or not all(k in result for k in ("crossings", "tracks_detail", "events"))
        ):
            raise RuntimeError("Invalid analysis identity or evidence")
        result["session_uvh_samples"] = result["uvh_samples"] + (
            prior["session_uvh_samples"] if continuing else 0
        )
        result.update(
            worker_id=self.worker_id,
            dispatch_ms=round((time.monotonic() - began) * 1000, 3),
            completed_at=time.time(),
        )
        checkpoint = (
            field_checkpoint.prepare(row, result, predecessor, restore is not None)
            if self.capacity_profile and not mode else None
        )
        # The worker has already advanced the tracker. Keep this slot and its ordered
        # result through temporary contention rather than re-running a completed job.
        while True:
            try:
                if checkpoint is None:
                    self.store.finish(row, result=result)
                else:
                    self.store.finish(row, result=result, checkpoint=checkpoint)
                    self._resident_tips[cid] = row["id"]
                    if restore is not None:
                        self.recovered_segments += 1
                        self.recovering = False
                # Include uploads and result receipt, exclude model startup,
                # catalog contention and failed or retried dispatches.
                if result["dispatch_ms"] > 0:
                    with self.owner.lock:
                        self.dispatches.append((result["frames"], result["dispatch_ms"]))
                        # A separate rate for the queue estimate. Include result
                        # validation and durable commit, exclude model startup.
                        if row.get("seconds") and row["seconds"] > 0:
                            self.media_rates.append((row["seconds"], time.monotonic() - began))
                        if self.capacity_profile:
                            self.owner.planner.observe(row, result["dispatch_ms"] / 1000)
                return
            except sqlite3.OperationalError as exc:
                if (getattr(exc, "sqlite_errorcode", 0) & 0xFF) not in (
                    sqlite3.SQLITE_BUSY,
                    sqlite3.SQLITE_LOCKED,
                ):
                    raise
                self.message = "Waiting for the field catalog to save analysis."
                if self.stopping.wait(0.25):
                    # A replacement process resumes from the last committed cursor.
                    return

    def release(self):
        if self.worker is not None:
            with self.owner.lock:
                worker, self.worker = self.worker, None
                self.dispatches.clear()
                self.media_rates.clear()
                self.prepare_until = 0.0
            try:
                worker.close()
            finally:
                self._unclaim()

    def _prewarm(self, controls):
        if self.hold_for_recording(controls):
            return False
        # The schedule may reserve models ahead of an armed window. It never
        # grants a lease or alters capture controls before the real start.
        if not self.capacity_profile:
            return False
        now = time.time()
        with self.owner.lock:
            upcoming = self.owner.upcoming
            if upcoming:
                planned = {cid: dict(c, enabled=True) if cid in upcoming else c
                           for cid, c in controls.items()}
                self.owner.planner.place(self.owner, planned)
            assigned = self.warm_spare or self.prepare_until > time.monotonic() or any(
                (cid in upcoming or active_capture(control, now)) and self.owner.assignments.get(cid) is self
                for cid, control in controls.items()
            )
        if assigned and not self.worker:
            self.loading = True
            try:
                self.worker = self.factory(self.root, self.store.home, self.stopping)
                self.last_use = time.monotonic()
                if self.prepare_until == float("inf"):
                    self.prepare_until = self.last_use + PREPARE_SECONDS
                self.message = None
            finally:
                self.loading = False
        return assigned

    def _read_ahead(self, controls, current):
        # No speculative inference or state changes. One bounded file read per lane.
        if not self.capacity_profile or (self.prefetch and self.prefetch.is_alive()):
            return
        with self.owner.lock:
            cameras = [cid for cid in self.owner.ids if self.owner.assignments.get(cid) is self
                       and controls[cid]["enabled"]]
            offset = cameras.index(current["camera"]) + 1 if current["camera"] in cameras else 0
        self.prefetch = Thread(target=read_ahead, daemon=True,
                               args=(self.store, self.archive, cameras[offset:]+cameras[:offset],
                                     current, self.stopping), name="field-prefetch")
        self.prefetch.start()

    def run(self):
        peers = self.lanes[1:] if self.owner is self else []
        for peer in peers:
            peer.thread.start()
        try:
            while not self.stopping.is_set():
                delay = 0
                prewarming = False
                try:
                    controls = self.store.wanted(queue_hint=True)
                    if isinstance(self.worker, InferenceProcess) and self.worker.proc.poll() is not None:
                        prewarming = True
                        raise RuntimeError("Analysis worker disconnected")
                    if self.tripped:
                        if all(
                            controls[c]["request_id"] == token
                            or controls[c]["action"] not in ("record_analyze", "analyze")
                            for c, token in self.blocked_at.items()
                        ):
                            self.stopping.wait(1)
                            continue
                        self.tripped, self.failures = False, 0
                        self.message = None
                    with self.owner.lock:
                        row = self.choose(controls)
                        if row:
                            self.current = row["camera"]
                            self.owner.leased.add(self.current)
                    if row is None:
                        prewarming = True
                        reserved = self._prewarm(controls)
                        prewarming = False
                        active = reserved or (not self.deferred and any(
                            active_capture(c, time.time()) for c in controls.values()))
                        if not active and time.monotonic() - self.last_use > 20:
                            self.release()
                        self.stopping.wait(0.4)
                        continue
                    self._read_ahead(controls, row)
                    self.analyze(row)
                    self.last_use = time.monotonic()
                    self.failures, self.message = 0, None
                except Exception:
                    if self.stopping.is_set():
                        break
                    logging.exception("Field analysis unavailable. Keeping queued segments.")
                    if self.current or prewarming:
                        self.cooling = True
                        self.failures += 1
                        self.message = "Inference unavailable. Check GPU and analysis.log. Retrying."
                        with self.owner.lock:
                            self.rejoining = self.capacity_profile and len(self.owner.lanes) > 1
                            self.warm_spare = False
                            if self.failures >= 3:
                                self.tripped = True
                                self.blocked_at = {c: r["request_id"] for c, r in controls.items()}
                                self.message = "Worker suspended. Restart analysis to retry."
                            for cid, lane in list(self.owner.assignments.items()):
                                if lane is self:
                                    del self.owner.assignments[cid]
                        self.release()
                        delay = 10
                    else:
                        delay = 1
                finally:
                    with self.owner.lock:
                        self.recovering = False
                        self.owner.leased.discard(self.current)
                        self.current = None
                if delay:
                    self.stopping.wait(delay)
                    self.cooling = False
        finally:
            self.release()
            if self.prefetch:
                self.prefetch.join(timeout=2)
            for peer in peers:
                peer.thread.join(timeout=12)

    def close(self):
        self.stopping.set()
        if self.thread.ident is not None:
            self.thread.join(timeout=12)
