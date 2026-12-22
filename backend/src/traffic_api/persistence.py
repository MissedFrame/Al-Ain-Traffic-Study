"""Metadata-only track persistence with a bounded ingress queue and SQLite outbox."""

from __future__ import annotations

import json
import queue
import shutil
from collections import deque
import sqlite3
import threading
import time
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

from traffic_api.database import SessionLocal
from traffic_api.models import AnalysisSession, VehicleTrack
from traffic_api import assessments

LABEL_CODES = {
    "person": "PERSON",
    "bicycle": "BICYCLE",
    "car": "CAR",
    "motorcycle": "MOTORCYCLE",
    "bus": "BUS",
    "truck": "TRUCK",
}
TRACK_MISS_LIMIT = 11  # OTC t_miss_max=10; it advances once per analyzed frame.
OUTBOX_LIMIT = 250_000
OUTBOX_RESERVED_CONTROL_ROWS = 64
DEFAULT_OUTBOX_MAX_BYTES = 256 * 1024 * 1024
OUTBOX_RESERVED_CONTROL_BYTES = 64 * 1024
DISK_STATS_INTERVAL_SECONDS = 1.0
ASSESSMENT_RECOVERY_INTERVAL_SECONDS = 1.0
ASSESSMENT_HEALTH_INTERVAL_SECONDS = 5.0


def _sqlite_journal_mode() -> str:
    """Use rollback journals on runtimes predating the WAL corruption fix."""
    version = sqlite3.sqlite_version_info
    fixed = version >= (3, 51, 3) or (3, 50, 7) <= version < (3, 51, 0) or (3, 44, 6) <= version < (3, 45, 0)
    return "WAL" if fixed else "DELETE"


class TrackWriter:
    """Persist track summaries off the analysis reader thread.

    The outbox stores only bounded JSON metadata (track IDs, boxes, labels and
    timestamps); JPEGs and image buffers are never accepted by this interface.
    """

    def __init__(
        self,
        database_url: str,
        outbox_path: str | Path,
        *,
        queue_size: int = 2048,
        batch_size: int = 100,
        outbox_max_bytes: int = DEFAULT_OUTBOX_MAX_BYTES,
        session_factory=SessionLocal,
    ) -> None:
        if queue_size < 1 or batch_size < 1 or outbox_max_bytes < 1:
            raise ValueError("queue_size, batch_size, and outbox_max_bytes must be positive")
        self.database_url = database_url
        self.outbox_path = Path(outbox_path)
        self.batch_size = batch_size
        self.outbox_max_bytes = int(outbox_max_bytes)
        self._session_factory = session_factory
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=queue_size)
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._closed = False
        self._camera_id: UUID | None = None
        self._model_version_id: UUID | None = None
        self._turning_context = None
        self._active_session_id: UUID | None = None
        self._last_error: str | None = None
        self._dropped_count = 0
        self._pending_outbox = 0
        self._pending_outbox_bytes = 0
        self._oldest_pending_created_at: datetime | None = None
        # Counts accepted queue events until a durable SQLite commit hands
        # them to the outbox counter. It stays nonzero while Queue.get() has
        # removed an event but before the outbox write has committed.
        self._pending_ingress = 0
        self._outbox_disk_bytes = 0
        self._disk_stats_checked_at = 0.0
        self._last_success_at: datetime | None = None
        self._status = "pending"
        self._retry_delay = 0.5
        self._retry_at = 0.0
        self._assessment_contexts: dict[tuple[str, str], dict] = {}
        self._assessment_ingress = 0
        self._assessment_ingress_bytes = 0
        self._assessment_journaled = 0
        self._assessment_journaled_bytes = 0
        self._assessment_dropped = 0
        self._assessment_database_health: dict[str, Any] = {}
        self._counting_context: dict[str, Any] | None = None
        self._ingress_sequence = 0
        self._journaled_sequence = 0
        self._pending_close: dict[str, Any] | None = None
        self._session_close = {"session_id": None, "state": "none", "error": None}
        self._inflight: dict[str, Any] | None = None
        self._wake = threading.Event()
        self._assessment_recovery_at = 0.0
        self._assessment_health_at = 0.0
        self._health_failed = False
        self._health_checked = None
        self._disk_free = None
        self._usage_samples = deque(maxlen=61)
        self._committed_rows = 0
        self._journaled_rows = 0

    def open(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._closed = False
            self.outbox_path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.outbox_path)) as connection:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS track_outbox ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT NOT NULL, created_at TEXT NOT NULL)"
                )
                # `id INTEGER PRIMARY KEY` is the rowid B-tree; remove the
                # redundant legacy index if this database predates this version.
                connection.execute("DROP INDEX IF EXISTS ix_track_outbox_id")
                pending_count, pending_bytes, oldest_created_at = connection.execute(
                    "SELECT COUNT(*), COALESCE(SUM(length(CAST(payload AS BLOB))), 0), "
                    "(SELECT created_at FROM track_outbox ORDER BY id LIMIT 1) FROM track_outbox"
                ).fetchone()
                with self._lock:
                    self._pending_outbox = int(pending_count)
                    self._pending_outbox_bytes = int(pending_bytes)
                    self._oldest_pending_created_at = _parse_timestamp_or_none(oldest_created_at)
                    # Stream one payload at a time even after a prolonged outage.
                    assessment_rows = connection.execute("SELECT payload FROM track_outbox")
                    self._usage_samples.clear()
                    self._usage_samples.append((time.monotonic(), pending_count, pending_bytes))
                    self._assessment_journaled = 0
                    self._assessment_journaled_bytes = 0
                    for (encoded,) in assessment_rows:
                        if json.loads(encoded).get("kind") == "assessment":
                            self._assessment_journaled += 1
                            self._assessment_journaled_bytes += len(encoded.encode("utf-8"))
            self._thread = threading.Thread(target=self._run, name="track-persistence", daemon=True)
            self._thread.start()

    def prepare_capture(self, camera_id: UUID, model_version_id: UUID, *, counting_context=None, turning_context=None) -> None:
        """Bind the immutable camera/model context before analysis starts."""
        if counting_context is not None:
            from traffic_api.passage_engine import validate_context
            counting_context = validate_context(deepcopy(counting_context))
        if turning_context is not None:
            from traffic_api.turning_engine import validate_context as validate_turning
            turning_context = validate_turning(deepcopy(turning_context))
        with self._lock:
            if self._session_close['state'] in {'pending', 'error'}:
                raise RuntimeError('prior_session_close_pending')
            self._camera_id = UUID(str(camera_id))
            self._model_version_id = UUID(str(model_version_id))
            self._counting_context = counting_context
            self._turning_context = turning_context

    def register_assessment_context(self, *, camera_id, session_id, bundle_id,
                                    classifier_model_version, taxonomy_version, provenance,
                                    detector_model_version_id=None) -> bool:
        """Queue a trusted, locally verified ready context; True is volatile acceptance."""
        with self._lock:
            try:
                if self._closed or self._camera_id is None or self._model_version_id is None:
                    raise ValueError("Persistence is not prepared")
                context = assessments.normalize_context(camera_id=camera_id, session_id=session_id,
                    bundle_id=bundle_id, classifier_model_version=classifier_model_version,
                    taxonomy_version=taxonomy_version, provenance=provenance,
                    detector_model_version_id=detector_model_version_id or self._model_version_id)
                if context["camera_id"] != str(self._camera_id) or context["detector_model_version_id"] != str(self._model_version_id):
                    raise ValueError("Assessment context differs from prepared camera/detector")
                key = context["camera_id"], context["session_id"]
                old = self._assessment_contexts.get(key)
                if old is not None:
                    if old != context:
                        raise ValueError("Assessment context is immutable within a session")
                    # Re-enqueue identical registration: an earlier volatile
                    # receipt may have failed before its SQLite commit.
                self._enqueue_locked({"kind": "assessment_context", "context": context})
            except (ValueError, TypeError, queue.Full):
                self._assessment_dropped += 1
                return self._reject("Assessment context registration rejected")
            if len(self._assessment_contexts) >= assessments.MAX_CONTEXT_CACHE:
                self._assessment_contexts.pop(next(iter(self._assessment_contexts)))
            self._assessment_contexts[key] = context
            return True

    def submit_assessment(self, event: dict[str, Any]) -> bool:
        """Validate bounded P4 metadata and enqueue only; never performs file/SQL work."""
        with self._lock:
            try:
                if self._closed or not isinstance(event, dict):
                    raise ValueError("Assessment ingress closed or invalid")
                context = self._assessment_contexts.get((event.get("camera_id"), event.get("session_id")))
                if context is None:
                    raise ValueError("Assessment context is not registered")
                validated = assessments.validate_against_context(event, context)
                envelope = {"kind": "assessment", "assessment": validated}
                size = len(json.dumps(envelope, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
                self._enqueue_locked(envelope)
            except (ValueError, TypeError, queue.Full):
                self._assessment_dropped += 1
                return self._reject("Assessment ingress rejected")
            self._assessment_ingress += 1
            self._assessment_ingress_bytes += size
            return True

    def submit_frame(
        self,
        camera_id: UUID,
        session_id: UUID | str,
        frame_id: int,
        timestamp: datetime | str,
        objects: list[dict[str, Any]],
        tracking: dict[str, Any] | None = None,
        source_time: dict[str, Any] | None = None,
        speed: dict[str, Any] | None = None,
    ) -> bool:
        """Nonblocking enqueue of one validated analyzed frame's metadata."""
        with self._lock:
            if self._closed or self._camera_id is None or self._model_version_id is None:
                return self._reject("Persistence is not prepared")
            if UUID(str(camera_id)) != self._camera_id:
                return self._reject("Frame camera does not match prepared camera")
            sid = UUID(str(session_id))
            if (self._session_close['state'] in {'pending', 'error'}
                    or self._session_close['session_id'] == str(sid)):
                return self._reject('Session frame admission is closed')
            ts = _timestamp(timestamp)
            if tracking is not None and not isinstance(tracking, dict):
                return self._reject("Tracking metadata is invalid")
            motion_mode = tracking is not None and tracking.get("algorithm") in ("motion_v1", "motion_v2")
            normalized = []
            prefix = f"{sid}:"
            for item in objects:
                label = item.get("label")
                track_id = item.get("track_id")
                box = item.get("box")
                confidence = item.get("confidence")
                if isinstance(track_id, str):
                    if track_id.startswith(prefix):
                        track_id = track_id[len(prefix):]
                    if track_id.isdecimal():
                        track_id = int(track_id)
                if label not in LABEL_CODES or isinstance(track_id, bool) or not isinstance(track_id, int) or track_id < 0:
                    continue
                if not isinstance(box, list) or len(box) != 4 or any(
                    isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 1 for v in box
                ):
                    continue
                if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not 0 <= confidence <= 1:
                    continue
                normalized.append({
                    "track_id": track_id,
                    "label": label,
                    "confidence": float(confidence),
                    "box": [float(v) for v in box],
                })
                if motion_mode:
                    confirmed = item.get("confirmed")
                    track_hits = item.get("track_hits")
                    first_frame_id = item.get("first_frame_id")
                    first_seen_at = item.get("first_seen_at")
                    if not isinstance(confirmed, bool):
                        return self._reject("Motion track confirmation metadata is invalid")
                    if isinstance(track_hits, bool) or not isinstance(track_hits, int) or track_hits < 1:
                        return self._reject("Motion track hit count is invalid")
                    if isinstance(first_frame_id, bool) or not isinstance(first_frame_id, int) or first_frame_id < 0:
                        return self._reject("Motion track first frame metadata is invalid")
                    if first_seen_at is not None:
                        try:
                            first_seen_at = _timestamp(first_seen_at).isoformat()
                        except (TypeError, ValueError):
                            return self._reject("Motion track first-seen timestamp is invalid")
                    normalized[-1].update({
                        "confirmed": confirmed,
                        "track_hits": track_hits,
                        "first_frame_id": first_frame_id,
                        "first_seen_at": first_seen_at,
                    })
            normalized_tracking = None
            if tracking is not None:
                if not isinstance(tracking, dict) or tracking.get("algorithm") not in ("motion_v1", "motion_v2"):
                    return self._reject("Tracking metadata uses an unsupported algorithm")
                ended_ids = tracking.get("ended_ids")
                lost_seconds = tracking.get("max_lost_seconds")
                min_hits = tracking.get("min_hits")
                if not isinstance(ended_ids, list) or len(ended_ids) > 1000:
                    return self._reject("Tracking end-ID list is invalid")
                if (isinstance(lost_seconds, bool) or not isinstance(lost_seconds, (int, float))
                        or not 0 < lost_seconds <= 120):
                    return self._reject("Tracking retention metadata is invalid")
                if isinstance(min_hits, bool) or not isinstance(min_hits, int) or not 1 <= min_hits <= 100:
                    return self._reject("Tracking confirmation metadata is invalid")
                normalized_ended_ids = []
                for raw_id in ended_ids:
                    if not isinstance(raw_id, str) or not raw_id.startswith(prefix):
                        return self._reject("Ended track ID does not match the active session")
                    suffix = raw_id[len(prefix):]
                    if not suffix.isdecimal() or int(suffix) > 2**63 - 1:
                        return self._reject("Ended track ID is invalid")
                    normalized_ended_ids.append(int(suffix))
                normalized_tracking = {
                    "algorithm": tracking["algorithm"],
                    "ended_ids": normalized_ended_ids,
                    "max_lost_seconds": float(lost_seconds),
                    "min_hits": min_hits,
                }
            payload = {
                "kind": "frame",
                "camera_id": str(self._camera_id),
                "model_version_id": str(self._model_version_id),
                "session_id": str(sid),
                "frame_id": int(frame_id),
                "timestamp": ts.isoformat(),
                "objects": normalized,
                "tracking": normalized_tracking,
            }
            try:
                from traffic_api.live_speed import validate_source_time,validate_speed
                if source_time is not None:payload['source_time']=validate_source_time(source_time)
                if speed is not None:
                    payload['speed']=validate_speed(speed,camera_id=self._camera_id,session_id=str(sid),
                        frame_id=int(frame_id),source_time=payload.get('source_time'))
            except (ValueError,TypeError,KeyError,OverflowError,ZeroDivisionError):
                return self._reject('Speed metadata is invalid')
            if self._counting_context is not None:
                # prepare_capture owns this validated snapshot. It is replaced,
                # never mutated, so already queued frames retain their revision.
                payload['counting_context'] = self._counting_context
            if self._turning_context is not None:
                payload['turning_context'] = self._turning_context
            try:
                self._enqueue_locked(payload)
            except queue.Full:
                return self._reject("Persistence ingress queue is full")
            self._active_session_id = sid
            self._status = "pending"
            return True

    def end_session(self, session_id: UUID | str, reason: str) -> bool:
        """Return ownership receipt, not a durability acknowledgement."""
        sid = UUID(str(session_id))
        reason = reason[:48] if isinstance(reason, str) else "ended"
        with self._lock:
            if self._session_close['session_id'] == str(sid):
                return True
            if self._session_close['state'] in {'pending', 'error'} or self._closed:
                return False
            event = {"kind": "end", "session_id": str(sid), "reason": reason or "ended"}
            if self._camera_id is not None and self._model_version_id is not None:
                event["camera_id"] = str(self._camera_id)
                event["model_version_id"] = str(self._model_version_id)
            try:
                self._enqueue_locked(event)
            except queue.Full:
                self._ingress_sequence += 1
                event['_ingress_sequence'] = self._ingress_sequence
                self._pending_close = event
                self._pending_ingress += 1
            self._session_close = {'session_id': str(sid), 'state': 'pending', 'error': None}
            self._wake.set()
            if self._active_session_id == sid:
                self._active_session_id = None
            self._status = "pending"
            return True

    def _enqueue_locked(self, event) -> None:
        sequence = self._ingress_sequence + 1
        event['_ingress_sequence'] = sequence
        self._queue.put_nowait(event)
        self._ingress_sequence = sequence
        self._pending_ingress += 1
        self._wake.set()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            self._refresh_disk_bytes_locked()
            pending = self._pending_ingress + self._pending_outbox
            oldest_age = None
            if self._oldest_pending_created_at is not None:
                oldest_age = max(
                    0.0,
                    (datetime.now(timezone.utc) - self._oldest_pending_created_at).total_seconds(),
                )
            status = "error" if self._last_error else ("pending" if pending else "ok")
            return {
                "status": status,
                "pending": pending,
                **self._capacity_locked(),
                "outbox_pending_bytes": self._pending_outbox_bytes,
                "outbox_disk_bytes": self._outbox_disk_bytes,
                "oldest_pending_age_seconds": round(oldest_age, 3) if oldest_age is not None else None,
                "error": self._last_error,
                "dropped_count": self._dropped_count,
                "last_success_at": self._last_success_at.isoformat() if self._last_success_at else None,
                "active_session_id": str(self._active_session_id) if self._active_session_id else None,
                "ingress_pending": self._pending_ingress,
                "journal_pending": self._pending_outbox,
                "session_close": dict(self._session_close),
                "capture_start_blocked": self._session_close['state'] in {'pending', 'error'},
                "assessments": {
                    "queue_accepted_volatile": self._assessment_ingress,
                    "queue_pending_bytes": self._assessment_ingress_bytes,
                    "sqlite_journaled": self._assessment_journaled,
                    "sqlite_pending_bytes": self._assessment_journaled_bytes,
                    "dropped_count": self._assessment_dropped,
                    **self._assessment_database_health,
                    "health_sample_failed": self._health_failed,
                    "health_sample_at": self._health_checked,
                },
                "sqlite_version": sqlite3.sqlite_version,
                "sqlite_journal_mode": _sqlite_journal_mode().lower(),
                "sqlite_synchronous": "full",
            }

    def _capacity_locked(self):
        # This is net growth, so draining queues have no projected saturation.
        now = time.monotonic()
        rows, size = self._pending_outbox, self._pending_outbox_bytes
        samples = self._usage_samples
        while samples and now - samples[0][0] > 61:
            samples.popleft()
        if not samples or now - samples[-1][0] >= 1:
            samples.append((now, rows, size))
        start, first_rows, first_size = samples[0]
        elapsed = now - start
        row_cap = OUTBOX_LIMIT - OUTBOX_RESERVED_CONTROL_ROWS
        cap = self.outbox_max_bytes - min(OUTBOX_RESERVED_CONTROL_BYTES, self.outbox_max_bytes // 10)
        remaining = []
        for used, old, limit in ((rows, first_rows, row_cap), (size, first_size, cap)):
            if used >= limit:
                remaining.append(0)
            elif elapsed >= 5 and used > old:
                remaining.append(int((limit - used) * elapsed / (used - old)))
        eta = min(remaining, default=None)
        pressure = max(rows / row_cap, size / cap)
        warning = pressure >= .8 or (eta is not None and eta <= 900)
        return {
            "outbox_payload_limit": cap, "outbox_row_limit": row_cap,
            "outbox_seconds_remaining": eta, "outbox_warning": warning,
            "disk_free_bytes": self._disk_free,
            "disk_warning": self._disk_free is not None and self._disk_free < 2 * 1024**3,
            "accepted_since_start": self._ingress_sequence,
            "journaled_since_start": self._journaled_rows,
            "committed_since_start": self._committed_rows,
        }

    def _refresh_disk_bytes_locked(self) -> None:
        now = time.monotonic()
        if now - self._disk_stats_checked_at < DISK_STATS_INTERVAL_SECONDS:
            return
        total = 0
        for path in (
            self.outbox_path,
            Path(f"{self.outbox_path}-wal"),
            Path(f"{self.outbox_path}-shm"),
        ):
            try:
                total += path.stat().st_size
            except OSError:
                pass
        try:
            self._disk_free = shutil.disk_usage(self.outbox_path.parent).free
        except OSError:
            self._disk_free = None
        self._outbox_disk_bytes = total
        self._disk_stats_checked_at = now

    def close(self, timeout: float = 5.0) -> dict[str, Any]:
        """Stop after local FULL journaling; PostgreSQL backlog may remain."""
        with self._lock:
            self._closed = True
            thread = self._thread
            self._wake.set()
        if thread and thread is not threading.current_thread():
            thread.join(timeout=max(0.0, timeout))
        state = self.snapshot()
        alive = bool(thread and thread.is_alive())
        return {"completed": not alive and state['ingress_pending'] == 0
                    and not state['capture_start_blocked'],
                "worker_alive": alive, "ingress_pending": state['ingress_pending'],
                "journal_pending": state['journal_pending'],
                "session_close": state['session_close'], "error": state['error']}

    def _reject(self, error: str) -> bool:
        self._dropped_count += 1
        self._last_error = error
        self._status = "error"
        return False

    def _run(self) -> None:
        # Keep a failed dequeued head in bounded writer-owned memory. No later
        # ingress or close may overtake it, including during local disk failure.
        try:
            with closing(sqlite3.connect(self.outbox_path, timeout=2.0)) as outbox:
                outbox.execute(f"PRAGMA journal_mode={_sqlite_journal_mode()}")
                outbox.execute("PRAGMA synchronous=FULL")
                journaled_this_turn = 0
                while True:
                    self._wake.clear()
                    with self._lock:
                        if (self._pending_close is not None and self._inflight is None
                                and self._journaled_sequence + 1 == self._pending_close['_ingress_sequence']):
                            self._inflight = self._pending_close
                        event = self._inflight
                    if event is None:
                        try:
                            event = self._queue.get_nowait()
                        except queue.Empty:
                            event = None
                        with self._lock:
                            self._inflight = event
                    if event is not None:
                        try:
                            self._store_outbox(outbox, event)
                        except Exception as exc:
                            outbox.rollback()
                            self._record_local_failure(exc, event=event)
                            # One replay quantum may free quota, then retry the
                            # same head on the next turn, never the close first.
                            self._try_replay(outbox)
                            self._wake.wait(.05)
                            continue
                        with self._lock:
                            self._inflight = None
                            slot = event is self._pending_close
                            if slot:
                                self._pending_close = None
                        if not slot:
                            self._queue.task_done()
                        journaled_this_turn += 1
                    with self._lock:
                        if self._closed and self._pending_ingress == 0:
                            return
                        if (event is not None and self._pending_ingress
                                and journaled_this_turn < self.batch_size):
                            continue
                    self._try_replay(outbox)
                    journaled_this_turn = 0
                    if event is None:
                        self._wake.wait(.05)
        except Exception as exc:
            with self._lock:
                self._last_error = f"Persistence worker stopped ({type(exc).__name__})"
                self._status = "error"
                if self._session_close['state'] == 'pending':
                    self._session_close.update(state='error', error=self._last_error)

    def _try_replay(self, outbox) -> None:
        if time.monotonic() < self._retry_at:
            return
        try:
            self._replay(outbox)
            self._retry_delay = .5
            self._retry_at = 0.0
        except Exception as exc:
            self._set_db_error(exc)

    def _set_db_error(self, exc: Exception) -> None:
        from traffic_api.live_speed import SpeedEvidenceConflict
        with self._lock:
            self._last_error = ('Speed evidence conflict; journal retained for review'
                if isinstance(exc,SpeedEvidenceConflict) else f"Database persistence unavailable ({type(exc).__name__})")
            self._status = "error"
        self._retry_at = time.monotonic() + self._retry_delay
        self._retry_delay = min(30.0, self._retry_delay * 2)

    def _record_local_failure(self, exc: Exception, *, consumed_ingress: bool = False, event=None) -> None:
        with self._lock:
            self._last_error = f"Local persistence failed ({type(exc).__name__})"
            self._status = "error"
            if self._session_close['state'] in {'pending', 'error'}:
                self._session_close.update(state='error', error=self._last_error)

    def _store_outbox(self, outbox: sqlite3.Connection, event: dict[str, Any]) -> None:
        encoded = json.dumps({k: v for k, v in event.items() if k != "_ingress_sequence"}, separators=(",", ":"), allow_nan=False, ensure_ascii=False)
        payload_bytes = len(encoded.encode("utf-8"))
        with self._lock:
            current = self._pending_outbox
            current_bytes = self._pending_outbox_bytes
        row_reserve = min(OUTBOX_RESERVED_CONTROL_ROWS, OUTBOX_LIMIT // 10)
        row_limit = OUTBOX_LIMIT if event.get("kind") == "end" else OUTBOX_LIMIT - row_reserve
        if current >= row_limit:
            raise RuntimeError("SQLite persistence outbox reached its configured safety limit")
        # Keep a small bounded slice of the payload budget available for a
        # session-close event, even when frame events fill their normal budget.
        control_reserve = min(OUTBOX_RESERVED_CONTROL_BYTES, self.outbox_max_bytes // 10)
        frame_limit = self.outbox_max_bytes - control_reserve
        limit = self.outbox_max_bytes if event.get("kind") == "end" else frame_limit
        if current_bytes + payload_bytes > limit:
            raise RuntimeError("SQLite persistence outbox reached its configured payload-byte limit")
        created_at = datetime.now(timezone.utc).isoformat()
        outbox.execute(
            "INSERT INTO track_outbox(payload, created_at) VALUES (?, ?)",
            (encoded, created_at),
        )
        outbox.commit()
        with self._lock:
            self._journaled_sequence = max(self._journaled_sequence, event.pop('_ingress_sequence', 0))
            if event.get('kind') == 'end' and self._session_close['session_id'] == event['session_id']:
                self._session_close.update(state='journaled', error=None)
            if self._last_error and self._last_error.startswith('Local persistence failed'):
                self._last_error = None
            self._journaled_rows += 1
            self._pending_outbox = current + 1
            self._pending_outbox_bytes = current_bytes + payload_bytes
            if self._pending_ingress > 0:
                self._pending_ingress -= 1
            if self._oldest_pending_created_at is None:
                self._oldest_pending_created_at = _parse_timestamp_or_none(created_at)
            if event.get("kind") == "assessment":
                self._assessment_ingress = max(0, self._assessment_ingress - 1)
                self._assessment_ingress_bytes = max(0, self._assessment_ingress_bytes - payload_bytes)
                self._assessment_journaled += 1
                self._assessment_journaled_bytes += payload_bytes

    def _replay(self, outbox: sqlite3.Connection) -> dict[str, int]:
        rows = outbox.execute(
            "SELECT id,payload,created_at FROM track_outbox ORDER BY id LIMIT ?", (self.batch_size,)
        ).fetchall()
        if not rows:
            # Missing-track inbox work is independent of SQLite head order.
            now = time.monotonic()
            recovery_due = now >= self._assessment_recovery_at
            if recovery_due:
                with self._session_factory() as session:
                    assessments.resolve_pending(session, self.batch_size)
                    session.commit()
                self._assessment_recovery_at = now + ASSESSMENT_RECOVERY_INTERVAL_SECONDS
            self._sample_health()
            with self._lock:
                self._pending_outbox = 0
                self._pending_outbox_bytes = 0
                self._oldest_pending_created_at = None
            return {"processed": 0, "remaining": 0}
        with self._session_factory() as session:
            from traffic_api.passage_store import replay_batch
            removed_assessments = removed_assessment_bytes = 0
            with replay_batch(session):
                for row_id, encoded, created_at in rows:
                    event = json.loads(encoded)
                    if event.get("kind") in {"assessment_context", "assessment"}:
                        if event["kind"] == "assessment":
                            removed_assessments += 1
                            removed_assessment_bytes += len(encoded.encode("utf-8"))
                        try:
                            with session.begin_nested():
                                self._apply(session, event)
                        except (ValueError, TypeError, KeyError, IntegrityError) as exc:
                            reason = str(exc) if isinstance(exc, ValueError) else "assessment_database_constraint_rejected"
                            # Only controlled technical reason codes, never driver SQL/paths.
                            if not reason.replace("_", "").isalnum() or len(reason) > 128:
                                reason = "assessment_contract_rejected"
                            assessments.quarantine(session, event, reason)
                    else:
                        self._apply(session, event)
            assessments.resolve_pending(session, self.batch_size)
            now = time.monotonic()
            from traffic_api.turning_store import flush_states
            flush_states(session)
            session.commit()
        self._assessment_recovery_at = now + ASSESSMENT_RECOVERY_INTERVAL_SECONDS
        try:
            outbox.executemany("DELETE FROM track_outbox WHERE id=?", [(row[0],) for row in rows])
            outbox.commit()
        except Exception:
            outbox.rollback()
            raise
        removed_bytes = sum(len(row[1].encode("utf-8")) for row in rows)
        next_oldest = outbox.execute(
            "SELECT created_at FROM track_outbox ORDER BY id LIMIT 1"
        ).fetchone()
        with self._lock:
            self._pending_outbox = max(0, self._pending_outbox - len(rows))
            self._pending_outbox_bytes = max(0, self._pending_outbox_bytes - removed_bytes)
            self._oldest_pending_created_at = (
                _parse_timestamp_or_none(next_oldest[0]) if next_oldest else None
            )
            self._last_success_at = datetime.now(timezone.utc)
            self._committed_rows += len(rows)
            self._assessment_journaled = max(0, self._assessment_journaled - removed_assessments)
            self._assessment_journaled_bytes = max(0, self._assessment_journaled_bytes - removed_assessment_bytes)
            if self._last_error and "persistence" in self._last_error.lower() and self._pending_outbox == 0:
                self._last_error = None

        # Only after both commits, so diagnostics cannot poison or retry a batch.
        if removed_assessments:
            self._assessment_health_at = min(self._assessment_health_at, time.monotonic() + 1)
        self._sample_health()
        return {"processed": len(rows), "remaining": self._pending_outbox}

    def _sample_health(self):
        now = time.monotonic()
        if now < self._assessment_health_at:
            return
        self._assessment_health_at = now + ASSESSMENT_HEALTH_INTERVAL_SECONDS
        try:
            with self._session_factory() as session:
                sample = assessments.database_health(session)
        except Exception:
            with self._lock:
                self._health_failed = True
            return
        with self._lock:
            self._assessment_database_health = sample
            self._health_checked = datetime.now(timezone.utc).isoformat()
            self._health_failed = False

    def _apply(self, session: Session, event: dict[str, Any]) -> None:
        if event["kind"] == "assessment_context":
            assessments.apply_context(session, event["context"])
            return
        if event["kind"] == "assessment":
            assessments.apply_assessment(session, event["assessment"])
            return
        if event["kind"] == "end":
            sid = UUID(event["session_id"])
            row = session.get(AnalysisSession, sid, with_for_update=True)
            if row is None and event.get("camera_id") and event.get("model_version_id"):
                now = datetime.now(timezone.utc)
                row = AnalysisSession(
                    id=sid,
                    camera_id=UUID(event["camera_id"]),
                    model_version_id=UUID(event["model_version_id"]),
                    started_at=now,
                    ended_at=now,
                    end_reason=event["reason"],
                )
                session.add(row)
            if row and row.ended_at is None:
                row.ended_at = datetime.now(timezone.utc)
                row.end_reason = event["reason"]
            session.execute(
                update(VehicleTrack)
                .where(VehicleTrack.session_id == sid, VehicleTrack.ended_at.is_(None))
                .values(ended_at=VehicleTrack.last_seen_at, end_reason=event["reason"])
            )
            from traffic_api.passage_store import end_session
            end_session(session, sid)
            from traffic_api.turning_store import end_session as end_turning
            end_turning(session, sid)
            return

        sid = UUID(event["session_id"])
        camera_id = UUID(event["camera_id"])
        model_id = UUID(event["model_version_id"])
        timestamp = _timestamp(event["timestamp"])
        analysis_session = session.get(AnalysisSession, sid, with_for_update=True)
        if analysis_session is None:
            analysis_session = AnalysisSession(
                id=sid,
                camera_id=camera_id,
                model_version_id=model_id,
                started_at=timestamp,
            )
            session.add(analysis_session)
            session.flush()
        elif analysis_session.camera_id != camera_id or analysis_session.model_version_id != model_id:
            raise ValueError("Analysis session identity changed within a session")
        if analysis_session.ended_at is not None:
            if (event.get('speed') or {}).get('measurements'):
                from traffic_api.live_speed import verify_speed_retry
                verify_speed_retry(session,event)
            return  # Drop late stdout frames after an explicit session-close event.
        if analysis_session.last_frame_id is not None and event["frame_id"] <= analysis_session.last_frame_id:
            if (event.get('speed') or {}).get('measurements'):
                from traffic_api.live_speed import verify_speed_retry
                verify_speed_retry(session,event)
            return  # Idempotent replay after PostgreSQL commit but before local outbox delete.
        analysis_session.last_frame_id = event["frame_id"]
        session.flush()

        seen_ids = sorted({obj["track_id"] for obj in event["objects"]})
        motion_mode = (event.get("tracking") or {}).get("algorithm") in ("motion_v1", "motion_v2")
        absent = update(VehicleTrack).where(
            VehicleTrack.session_id == sid,
            VehicleTrack.ended_at.is_(None),
            VehicleTrack.source_track_id.not_in(seen_ids) if seen_ids else True,
        ).values(missed_frame_count=VehicleTrack.missed_frame_count + 1)
        session.execute(absent)
        if not motion_mode:
            session.execute(
                update(VehicleTrack)
                .where(
                    VehicleTrack.session_id == sid,
                    VehicleTrack.ended_at.is_(None),
                    VehicleTrack.missed_frame_count >= TRACK_MISS_LIMIT,
                )
                .values(ended_at=VehicleTrack.last_seen_at, end_reason="not_seen")
            )
        values_by_track_id: dict[int, dict[str, Any]] = {}
        returned_tracks = {}
        for obj in event["objects"]:
            if motion_mode and not obj.get("confirmed", False):
                continue
            label = obj["label"]
            first_seen = _timestamp(obj["first_seen_at"]) if motion_mode and obj.get("first_seen_at") else timestamp
            observation_count = obj["track_hits"] if motion_mode else 1
            first_frame = obj["first_frame_id"] if motion_mode else event["frame_id"]
            values_by_track_id[obj["track_id"]] = {
                "id": uuid4(),
                "camera_id": camera_id,
                "session_id": sid,
                "source_track_id": obj["track_id"],
                "model_version_id": model_id,
                "vehicle_class_code": LABEL_CODES[label],
                "observed_label": label,
                "started_at": first_seen,
                "ended_at": None,
                "last_seen_at": timestamp,
                "observation_count": observation_count,
                "missed_frame_count": 0,
                "first_frame_id": first_frame,
                "last_frame_id": event["frame_id"],
                "last_box": obj["box"],
                "end_reason": None,
                "confidence": obj["confidence"],
            }
        if values_by_track_id:
            # One statement per frame. Keep events separate so frame watermarks,
            # tentative motion tracks, and per-frame legacy observation counts
            # are still applied in source order by _replay(). Duplicate source
            # IDs within a malformed frame collapse to the last observation.
            statement = pg_insert(VehicleTrack).values(list(values_by_track_id.values()))
            statement = statement.on_conflict_do_update(
                constraint="uq_track_session_source_id",
                set_={
                    "observed_label": statement.excluded.observed_label,
                    "vehicle_class_code": statement.excluded.vehicle_class_code,
                    "last_seen_at": statement.excluded.last_seen_at,
                    "last_frame_id": statement.excluded.last_frame_id,
                    "last_box": statement.excluded.last_box,
                    "confidence": statement.excluded.confidence,
                    "observation_count": (
                        func.greatest(VehicleTrack.observation_count, statement.excluded.observation_count)
                        if motion_mode
                        else VehicleTrack.observation_count + 1
                    ),
                    "missed_frame_count": 0,
                    "ended_at": VehicleTrack.ended_at,
                    "end_reason": VehicleTrack.end_reason,
                },
                where=VehicleTrack.ended_at.is_(None),
            )
            if event.get('turning_context') is not None or (event.get('counting_context') or {}).get('lines'):
                returned=session.execute(statement.returning(VehicleTrack.id,VehicleTrack.source_track_id,
                                                             VehicleTrack.camera_id,VehicleTrack.ended_at)).all()
                returned_tracks = {row.source_track_id: row for row in returned}
            else:
                session.execute(statement)
        ended_ids = (event.get("tracking") or {}).get("ended_ids", []) if motion_mode else []
        if ended_ids:
            session.execute(
                update(VehicleTrack)
                .where(
                    VehicleTrack.session_id == sid,
                    VehicleTrack.source_track_id.in_(ended_ids),
                    VehicleTrack.ended_at.is_(None),
                )
                .values(ended_at=VehicleTrack.last_seen_at, end_reason="tracker_lost")
            )
        from traffic_api.passage_store import apply_frame
        # Passage counting previously read only still-open tracks after
        # tracker closure. Turning uses the pre-closure RETURNING rows.
        open_tracks = returned_tracks
        if ended_ids and returned_tracks:
            open_tracks = returned_tracks.copy()
            for identity in ended_ids:
                open_tracks.pop(identity, None)
        apply_frame(session, event, tracks=open_tracks)
        if event.get('speed') is not None:
            from traffic_api.live_speed import apply_speed_frame
            apply_speed_frame(session,event)
        if event.get('turning_context') is not None:
            from traffic_api.turning_store import apply_frame as apply_turning
            apply_turning(session,event,tracks=returned_tracks)


def _timestamp(value: datetime | str) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Track timestamps must include a timezone")
    return value.astimezone(timezone.utc)


def _parse_timestamp_or_none(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        return _timestamp(value)
    except (TypeError, ValueError):
        return None
