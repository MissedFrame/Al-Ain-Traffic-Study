"""Host-only exploratory UVH history and read-only event projections.

This is deliberately separate from the approved classifier, operator reviews,
and report snapshots. The journal owns its own SQLite connection; a slow
PostgreSQL read must never block that writer or the live frame consumer.
"""
from __future__ import annotations

from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
from hmac import compare_digest
from itertools import batched
from pathlib import Path
import json
import queue
import re
import sqlite3
import threading
import time
from uuid import UUID

from sqlalchemy import func, literal, select, union_all

from traffic_api.models import (
    AnalysisSession, PassageCoverageBucket, PassageEvent, PassageSession, TurningCoverageBucket, TurningEvent, TurningSession,
)
from traffic_api.persistence import _sqlite_journal_mode


_LABELS = ('LV', 'MV', 'HV', 'MC', 'UNKNOWN', 'PENDING')
_PAGE_SIZE = 2048
_MAX_UPDATES = 300
_SEAL_VERSION = 1
_FIELDS = ('track_id', 'epoch', 'revision', 'frame_id', 'elapsed_us',
           'study_class', 'reason', 'supporting_views')
_SCHEMA = """
CREATE TABLE IF NOT EXISTS live_uvh_lifecycle(
  session_id TEXT PRIMARY KEY REFERENCES live_uvh_sessions(session_id),
  tracking TEXT NOT NULL, terminal TEXT
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS live_uvh_sessions(
  session_id TEXT PRIMARY KEY, camera_id TEXT NOT NULL,
  model_sha256 TEXT NOT NULL, policy_sha256 TEXT NOT NULL, policy_id TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS live_uvh_revisions(
  session_id TEXT NOT NULL REFERENCES live_uvh_sessions(session_id),
  source_track_id INTEGER NOT NULL, epoch TEXT NOT NULL, revision INTEGER NOT NULL,
  frame_id INTEGER NOT NULL, elapsed_us INTEGER NOT NULL, study_class TEXT NOT NULL,
  reason TEXT NOT NULL, supporting_views INTEGER NOT NULL,
  journaled_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY(session_id, source_track_id, epoch, revision)
) WITHOUT ROWID;
"""


def _revision(sid, row):
    track_id, epoch, revision, frame, elapsed, label, reason, views = row
    match = re.fullmatch(re.escape(sid) + r':([1-9][0-9]{0,18})', track_id)
    if not match or label not in _LABELS:
        raise ValueError('Invalid session-qualified track or class')
    source = int(match.group(1))
    for value in (source, revision, frame, elapsed, views):
        if type(value) is not int or not 0 <= value < 2**63:
            raise ValueError('Invalid observation metadata')
    if not revision or not frame or not all(
        isinstance(v, str) and 0 < len(v) <= 256 for v in (epoch, reason)
    ):
        raise ValueError('Incomplete observation')
    return sid, source, epoch, revision, frame, elapsed, label, reason, views


def _validate_context(context):
    sid, camera, model, policy, policy_id = context
    if (str(UUID(sid)) != sid or str(UUID(camera)) != camera or
            not all(re.fullmatch('[a-f0-9]{64}', v) for v in (model, policy))):
        raise ValueError('Invalid session or model provenance')
    if not re.fullmatch('[a-zA-Z0-9_.-]{1,128}', policy_id):
        raise ValueError('Missing policy name')


def _append(db, context, updates):
    """Pin one provenance per session. Accept identical retries, never replace."""
    _validate_context(context)
    sid = context[0]
    rows = [_revision(sid, u) for u in updates]
    written = conflicts = 0
    with db:
        db.execute('INSERT OR IGNORE INTO live_uvh_sessions VALUES (?,?,?,?,?)', context)
        pinned = db.execute('SELECT * FROM live_uvh_sessions WHERE session_id=?', (sid,)).fetchone()
        sealed = db.execute('SELECT terminal FROM live_uvh_lifecycle WHERE session_id=?', (sid,)).fetchone()
        if pinned != context or (sealed and sealed[0] is not None):
            return 0, len(rows)
        for row in rows:
            result = db.execute(
                'INSERT INTO live_uvh_revisions(session_id,source_track_id,epoch,revision,frame_id,'
                'elapsed_us,study_class,reason,supporting_views) VALUES (?,?,?,?,?,?,?,?,?) '
                'ON CONFLICT(session_id,source_track_id,epoch,revision) DO NOTHING', row)
            if result.rowcount:
                written += 1
            else:
                previous = db.execute(
                    'SELECT frame_id,elapsed_us,study_class,reason,supporting_views FROM live_uvh_revisions '
                    'WHERE session_id=? AND source_track_id=? AND epoch=? AND revision=?', row[:4]).fetchone()
                conflicts += previous != row[4:]
    return written, conflicts


def _empty():
    return dict.fromkeys((*_LABELS, 'UNAVAILABLE', 'total'), 0)


def read_events(db, camera_id, session_id, *, spool=None):
    """A single statement preserves distinct events even on an identical route."""
    camera, sid = UUID(camera_id), UUID(session_id)
    passages = select(
        literal('passages').label('event_kind'), PassageEvent.source_track_id,
        PassageEvent.crossed_at.label('observed_at'), PassageEvent.line_id,
        PassageEvent.direction, PassageEvent.id.label('event_id'), PassageEvent.observed_label,
    ).where(PassageEvent.camera_id == camera, PassageEvent.session_id == sid)
    turns = select(
        literal('turns'), TurningEvent.source_track_id, TurningEvent.entered_at,
        TurningEvent.configuration_id,
        TurningEvent.from_approach + '>' + TurningEvent.to_approach + ':' + TurningEvent.turn,
        TurningEvent.id, TurningEvent.observed_label,
    ).where(TurningEvent.camera_id == camera, TurningEvent.session_id == sid)
    statement = union_all(passages, turns).order_by('observed_at', 'event_kind', 'event_id')
    statement = statement.execution_options(yield_per=_PAGE_SIZE)
    with db.execute(statement) as rows:
        if spool is not None:
            spool.capture(rows)
            return spool
        return list(rows)


def _canonical(value):
    # One newline-delimited JSON value per row. JSON escapes embedded newlines.
    return (json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n').encode('ascii')


def _history(db, context, tracking):
    """Seal every revision, including superseded and currently uncounted tracks.

    This checksum detects accidental edits and loss. It is not a signature
    against a party able to rewrite both the history and its receipt.
    """
    digest = sha256(b'live_uvh_history_v1\n')
    digest.update(_canonical(tuple(context)))
    digest.update(_canonical(tracking))
    count, contiguous = 0, True
    rows = db.execute(
        'SELECT session_id, source_track_id, epoch, revision, frame_id, elapsed_us, '
        'study_class, reason, supporting_views, journaled_at FROM live_uvh_revisions '
        'WHERE session_id=? ORDER BY revision, source_track_id, epoch', (context[0],))
    for count, row in enumerate(rows, 1):
        if row[3] != count:
            contiguous = False
        digest.update(_canonical(tuple(row)))
    return digest, count, contiguous


def _receipt_facts(db, context):
    facts = dict(context, complete=False, tracking={}, error='missing_session_receipt',
                 state='unknown', metrics={}, journaled=None, dropped=None, conflicts=None,
                 rejected=None, final_revision=None, integrity='unsealed')
    try:
        _validate_context(context)
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='live_uvh_lifecycle'").fetchone():
            return facts
        row = db.execute('SELECT tracking,terminal FROM live_uvh_lifecycle WHERE session_id=?', (context[0],)).fetchone()
        if not row:
            return facts
        tracking = json.loads(row['tracking'])
        if not isinstance(tracking, dict):
            raise ValueError('Invalid tracking context')
        facts['tracking'] = tracking
        if row['terminal'] is None:
            facts['error'] = 'session_not_finalized'
            return facts
        terminal = json.loads(row['terminal'])
        if (not isinstance(terminal, dict) or set(terminal) & (set(context.keys()) | {'tracking', 'integrity'})
                or not isinstance(terminal.get('metrics'), dict)):
            raise ValueError('Invalid receipt')
        if 'seal_version' not in terminal and 'history_sha256' not in terminal:
            # No backfilling a checksum from possibly incomplete historical data.
            return {**facts, **terminal, 'integrity': 'legacy', 'complete': False, 'error': 'legacy_unsealed'}
        expected = terminal.pop('history_sha256', None)
        digest, n, contiguous = _history(db, context, tracking)
        digest.update(_canonical(terminal))
        if (terminal.get('seal_version') != _SEAL_VERSION or not isinstance(expected, str)
                or not compare_digest(digest.hexdigest(), expected) or terminal.get('journaled') != n
                or (terminal.get('complete') and (not contiguous or terminal.get('final_revision') != n))):
            raise ValueError('Receipt does not match history')
        return {**facts, **terminal, 'history_sha256': expected, 'integrity': 'verified'}
    except (ValueError, TypeError, RecursionError):
        return dict(facts, integrity='failed', error='journal_integrity_failed', tracking={})


def read_votes(journal, camera_id, session_id, events, *, spool=None):
    """Read one consistent snapshot. Ambiguous timeline changes stay unavailable."""
    labels = {} if spool is None else spool.votes
    if not Path(journal).is_file():
        return None, labels
    with closing(sqlite3.connect(Path(journal).resolve().as_uri() + '?mode=ro', uri=True, timeout=.25)) as db:
        db.execute('BEGIN')
        db.row_factory = sqlite3.Row
        context = db.execute('SELECT * FROM live_uvh_sessions WHERE session_id=? AND camera_id=?',
                             (session_id, camera_id)).fetchone()
        if not context:
            return None, labels
        facts = _receipt_facts(db, context)
        if facts['integrity'] == 'failed':
            return facts, labels
        tracks = sorted({row[1] for row in events}) if spool is None else spool.track_ids()
        for keys in batched(tracks, 500):
            slots = ','.join('?' for _ in keys)
            # PostgreSQL stores the source ID but no media epoch. Do not
            # attach a vote from a different epoch after a clock reset.
            rows = db.execute(
                f"""WITH heads AS (
                        SELECT session_id, source_track_id, min(epoch) AS epoch, max(revision) AS revision
                        FROM live_uvh_revisions WHERE session_id=? AND source_track_id IN ({slots})
                        GROUP BY session_id,source_track_id HAVING min(epoch)=max(epoch)
                    )
                    SELECT r.* FROM live_uvh_revisions r JOIN heads
                    USING(session_id, source_track_id, epoch, revision)""", (session_id, *keys))
            for row in rows:
                if row['study_class'] not in _LABELS:
                    return dict(facts, complete=False, integrity='failed', error='journal_integrity_failed'), {}
                labels[row['source_track_id']] = dict(row)
        return facts, labels


def summarize_events(camera_id, session_id, events, labels):
    """One bucket per stored event, preserving original UTC quarter and route."""
    result = dict(session_id=session_id, camera_id=camera_id, passages=_empty(), turns=_empty())
    intervals = {}
    for kind, track, observed_at, geometry, direction, *_ in events:
        stamp = observed_at.astimezone(timezone.utc)
        quarter = stamp.replace(minute=stamp.minute // 15 * 15, second=0, microsecond=0)
        key = (quarter.isoformat(), kind, str(geometry), direction)
        if key not in intervals:
            intervals[key] = _empty()
        label = labels.get(track, {}).get('study_class', 'UNAVAILABLE')
        for bucket in (result[kind], intervals[key]):
            bucket[label] += 1
            bucket['total'] += 1
    result['as_of'] = datetime.now(timezone.utc).isoformat()
    result['intervals'] = [
        dict(start_utc=start, kind=kind, geometry_id=geometry, direction=direction, **counts)
        for (start, kind, geometry, direction), counts in sorted(intervals.items())
    ]
    return result


def project_events(journal, session_factory, camera_id, session_id):
    with session_factory() as db:
        events = read_events(db, camera_id, session_id)
    _, labels = read_votes(journal, camera_id, session_id, events)
    return summarize_events(camera_id, session_id, events, labels)


def export_reason(context, last_frame_id, geometry_frames):
    """Common eligibility check for live dashboard and frozen export."""
    if not context:
        return 'journal_unavailable'
    if context.get('integrity') == 'failed':
        return 'journal_integrity_failed'
    if context.get('integrity') != 'verified':
        return 'journal_unsealed'
    if context.get('complete') is not True or any(
            context.get(key) for key in ('dropped', 'conflicts', 'rejected', 'error', 'pending')):
        return 'journal_incomplete'
    # Source frame IDs can jump. Compare each geometry to the number actually
    # admitted, independently of the final source frame ID.
    metrics = context['metrics']
    watermark = metrics.get('last_frame_id')
    accepted = metrics.get('accepted_frames')
    if ((watermark is not None and (type(watermark) is not int or watermark != (last_frame_id or 0))) or
            (accepted is not None and (type(accepted) is not int or accepted < 0 or
                                       any(count != accepted for count in geometry_frames)))):
        return 'frame_mismatch'
    return None


def _journal_stamp(path):
    """Avoid rescanning unchanged, sealed histories at dashboard poll cadence.

    This is only a cache hint. An actual download always re-verifies the DB.
    """
    result = []
    for suffix in ('', '-wal', '-journal'):
        try:
            stat = Path(str(path) + suffix).stat()
            result.append((stat.st_ino, stat.st_size, stat.st_mtime_ns))
        except FileNotFoundError:
            result.append(None)
    return tuple(result)


def _measurement_status(db, sid):
    lines = db.get(PassageSession, sid)
    turns = db.get(TurningSession, sid)
    result, frame_counts = {}, []
    for kind, configured, table, geometry, frames in (
        ('passages', {str(row['id']) for row in lines.context['lines']} if lines else set(),
         PassageCoverageBucket, PassageCoverageBucket.line_id, PassageCoverageBucket.frame_count),
        ('turns', {str(turns.configuration_id)} if turns else set(),
         TurningCoverageBucket, TurningCoverageBucket.configuration_id, TurningCoverageBucket.analysed_frames),
    ):
        sums = {str(key): count for key, count in db.execute(select(geometry, func.sum(frames)).where(
            table.session_id == sid, frames > 0).group_by(geometry))}
        measured = set(sums)
        frame_counts.extend(sums.get(key, 0) for key in configured)
        result[kind] = ('unavailable' if not measured <= configured else
                        'unconfigured' if not configured else 'no_coverage' if not measured else
                        'partial' if measured != configured else 'observed')
    return result, frame_counts


class LiveTotals:
    """Cache append-only event multiplicities, never image data or event history.

    Counts catch late inserts at or below the high-water frame. Rebuild the
    affected kind on that uncommon path. Each refresh sees one PG snapshot.
    """

    def __init__(self, camera_id, session_id):
        self.key = camera_id, session_id
        self.tracks = {kind: Counter() for kind in ('passages', 'turns')}
        self.last = dict.fromkeys(self.tracks, -1)
        self.labels = {}
        self.counts = {kind: _empty() for kind in self.tracks}
        self.export_reason = 'verification_pending'
        self._stamp = self._receipt = None

    def _refresh_events(self, db, kind, model, frame, changed):
        where = (model.camera_id == UUID(self.key[0]), model.session_id == UUID(self.key[1]))
        n = db.scalar(select(func.count()).select_from(model).where(*where))
        bucket = self.counts[kind]
        if n == bucket['total']:
            return
        for rebuild in (False, True):
            if rebuild:
                self.last[kind] = -1
                self.tracks[kind].clear()
                self.counts[kind] = bucket = _empty()
            query = select(model.source_track_id, frame).where(*where, frame > self.last[kind])
            with db.execute(query.execution_options(yield_per=_PAGE_SIZE)) as rows:
                for track, fid in rows:
                    self.last[kind] = max(fid, self.last[kind])
                    self.tracks[kind][track] += 1
                    bucket[self.labels.get(track, 'UNAVAILABLE')] += 1
                    bucket['total'] += 1
                    changed.add(track)
            if n == bucket['total']:
                return
        raise ValueError('Unreconciled event count')

    def refresh(self, journal, sessions, dirty):
        changed = {t for t in dirty if any(t in counter for counter in self.tracks.values())}
        with sessions() as db:
            if db.get_bind().dialect.name == 'postgresql':
                db.connection(execution_options={'isolation_level': 'REPEATABLE READ', 'postgresql_readonly': True})
            self._refresh_events(db, 'passages', PassageEvent, PassageEvent.frame_after, changed)
            self._refresh_events(db, 'turns', TurningEvent, TurningEvent.exit_frame_after, changed)
            sid = UUID(self.key[1])
            status, frames = _measurement_status(db, sid)
            session = db.get(AnalysisSession, sid)
            closed = session and session.ended_at and session.camera_id == UUID(self.key[0])
            last_frame_id = session.last_frame_id if closed else None
        stamp = _journal_stamp(journal) if closed else None
        if changed or (closed and (stamp != self._stamp or not self._receipt or
                                   self._receipt['integrity'] == 'unsealed')):
            if closed:
                # A post-close change or repair can also affect cached heads.
                for tracks in self.tracks.values():
                    changed.update(tracks)
            self._receipt, votes = read_votes(journal, *self.key, ((None, track) for track in changed))
            self._stamp = stamp
            for track in changed:
                before = self.labels.get(track, 'UNAVAILABLE')
                after = votes.get(track, {}).get('study_class', 'UNAVAILABLE')
                if before != after:
                    self.labels[track] = after
                    for kind in self.tracks:
                        count = self.tracks[kind][track]
                        self.counts[kind][before] -= count
                        self.counts[kind][after] += count
        self.export_reason = ('session_open' if not closed else
                              'frame_mismatch' if 'unavailable' in status.values() else
                              export_reason(self._receipt, last_frame_id, frames))
        return dict(camera_id=self.key[0], session_id=self.key[1], measurement_status=status,
                    as_of=datetime.now(timezone.utc).isoformat(),
                    **{kind: dict(bucket) for kind, bucket in self.counts.items()})


class LiveUVHStore:
    """Nonblocking bounded admission, durable per-session history and cached totals."""

    def __init__(self, path, session_factory, *, capacity=32):
        self.path = Path(path)
        self._sessions = session_factory
        # Bound data packets separately. Lifecycle receipts must stay behind
        # already accepted updates, even when the data allowance is exhausted.
        self._packet_limit = max(1, capacity)
        self._queue = queue.Queue(maxsize=self._packet_limit + 2)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._refresh = threading.Event()
        self._threads = []
        self._camera = self._requested = self._counts = None
        self._storage_error = self._read_error = None
        self._export_reason = 'verification_pending'
        self._sessions_health = {}
        self._dirty = set()
        self._resync = False
        self._journaled = self._pending = self._dropped = self._conflicts = 0

    def bind_camera(self, camera_id):
        with self._lock:
            self._camera = str(UUID(str(camera_id)))
            self._counts = self._requested = self._read_error = None
            self._export_reason = 'verification_pending'

    def open(self):
        with self._lock:
            if any(t.is_alive() for t in self._threads):
                return
            self._stop.clear()
            self._threads = [threading.Thread(target=fn, daemon=True, name=name) for name, fn in (
                ('uvh-journal', self._writer), ('uvh-projection', self._reader))]
            for thread in self._threads:
                thread.start()

    def begin(self, sid, model, policy, policy_id, tracking):
        with self._lock:
            self._sessions_health[sid] = dict(dropped=0, conflicts=0, error=None)
            self._control('begin', (sid, self._camera, model, policy, policy_id), dict(tracking))

    def finish(self, sid, *, rejected, state, error, revision, metrics):
        # Queue the close receipt behind every accepted revision. Failure to
        # queue a receipt leaves the session visibly incomplete on disk.
        with self._lock:
            self._control('finish', (sid, self._camera), dict(rejected=rejected, state=state,
                          error=error, final_revision=revision, metrics=dict(metrics)))

    def _control(self, action, context, payload):
        try:
            if not self._camera or self._stop.is_set():
                raise queue.Full
            self._queue.put_nowait((action, context, payload))
            self._pending += 1
        except queue.Full:
            self._storage_error = 'session_receipt_unavailable'
            self._dropped += 1
            self._sessions_health.get(context[0], {})['error'] = self._storage_error

    def _receipt(self, db, action, context, payload):
        sid = context[0]
        if action == 'begin':
            # Never adopt or backfill a receipt for a pre-existing journal.
            _validate_context(context)
            with db:
                db.execute('INSERT INTO live_uvh_sessions VALUES (?,?,?,?,?)', context)
                db.execute('INSERT INTO live_uvh_lifecycle VALUES (?,?,NULL)', (sid, json.dumps(payload, allow_nan=False)))
            return
        with self._lock:
            health = dict(self._sessions_health.get(sid, {}))
        with db:
            # The history scan and publication of its terminal receipt must
            # observe one transaction, including in rollback-journal mode.
            db.execute('BEGIN IMMEDIATE')
            pinned = db.execute('SELECT * FROM live_uvh_sessions WHERE session_id=? AND camera_id=?', context).fetchone()
            row = db.execute('SELECT tracking FROM live_uvh_lifecycle WHERE session_id=? AND terminal IS NULL',
                             (sid,)).fetchone()
            if not pinned or not row or not health:
                raise ValueError('No matching open class journal')
            digest, n, contiguous = _history(db, pinned, json.loads(row[0]))
            problem = payload['error'] or health.get('error')
            if not contiguous or type(payload['final_revision']) is not int or n != payload['final_revision']:
                problem = problem or 'revision_gap'
            if payload['state'] != 'stopped' or payload['metrics'].get('errors'):
                problem = problem or 'classifier_interrupted'
            if payload['rejected'] or health.get('dropped') or health.get('conflicts'):
                problem = problem or 'incomplete_updates'
            terminal = dict(health, **payload, journaled=n, complete=not problem, seal_version=_SEAL_VERSION)
            terminal['error'] = problem
            digest.update(_canonical(terminal))
            terminal['history_sha256'] = digest.hexdigest()
            changed = db.execute('UPDATE live_uvh_lifecycle SET terminal=? WHERE session_id=? AND terminal IS NULL',
                                 (json.dumps(terminal), sid)).rowcount
            if changed != 1:
                raise ValueError('No open class journal')
        with self._lock:
            self._sessions_health.pop(sid, None)

    def submit(self, packet):
        """After supervisor session validation, enqueue scalar metadata only."""
        updates = packet.get('updates', [])
        if not updates:
            return True
        n = len(updates)
        with self._lock:
            if self._camera and self._threads and not self._stop.is_set() and n <= _MAX_UPDATES:
                try:
                    context = (packet['session_id'], self._camera, packet['model_sha256'],
                               packet['policy_sha256'], packet['policy_id'])
                    rows = [tuple(u[k] for k in _FIELDS) for u in updates]
                    # All producers hold _lock. The single consumer can only
                    # free capacity between the size check and admission.
                    if self._queue.qsize() >= self._packet_limit:
                        raise queue.Full
                    self._queue.put_nowait(('rows', context, rows))
                    self._pending += n
                    return True
                except (queue.Full, KeyError, TypeError):
                    pass
            self._dropped += n
            health = self._sessions_health.get(packet.get('session_id'))
            if health:
                health['dropped'] += n
            return False

    def snapshot(self, session_id=None):
        with self._lock:
            key = (self._camera, session_id) if session_id and self._camera else None
            if key != self._requested:
                self._requested = key
                self._resync = True
                self._counts = self._read_error = None
                self._export_reason = 'verification_pending'
            if key and not self._stop.is_set():
                self._refresh.set()
            return dict(storage=dict(journaled=self._journaled, pending=self._pending,
                                     dropped=self._dropped, conflicts=self._conflicts,
                                     error=self._storage_error or self._read_error), counts=self._counts,
                        export_eligible=self._export_reason is None, export_reason=self._export_reason)

    def close(self, timeout=3):
        deadline = time.monotonic() + timeout
        with self._lock:
            self._stop.set()
            self._refresh.set()
        for thread in self._threads:
            thread.join(max(0., deadline - time.monotonic()))

    def _writer(self):
        db = None
        try:
            while not self._stop.is_set() or not self._queue.empty():
                try:
                    action, context, rows = self._queue.get(timeout=.1)
                except queue.Empty:
                    continue
                size = len(rows) if action == 'rows' else 1
                written = conflicts = dropped = 0
                error = None
                try:
                    if db is None:
                        self.path.parent.mkdir(parents=True, exist_ok=True)
                        db = sqlite3.connect(self.path, timeout=.25)
                        db.execute(f'PRAGMA journal_mode={_sqlite_journal_mode()}')
                        db.execute('PRAGMA synchronous=FULL')
                        db.execute('PRAGMA foreign_keys=ON')
                        db.executescript(_SCHEMA)
                    if action == 'rows':
                        written, conflicts = _append(db, context, rows)
                    else:
                        self._receipt(db, action, context, rows)
                except (ValueError, TypeError, AttributeError, OverflowError):
                    dropped, error = size, 'invalid_revision'
                except (sqlite3.Error, OSError):
                    dropped, error = size, 'journal_unavailable'
                    if db is not None:
                        db.close()
                        db = None
                finally:
                    with self._lock:
                        self._journaled += written
                        self._conflicts += conflicts
                        self._dropped += dropped
                        self._pending -= size
                        health = self._sessions_health.get(context[0])
                        if health:
                            health['dropped'] += dropped
                            health['conflicts'] += conflicts
                            if error:
                                health['error'] = error
                        if written and self._requested == (context[1], context[0]):
                            self._dirty.update(int(row[0].split(':')[-1]) for row in rows)
                            if len(self._dirty) > 8192:
                                self._dirty.clear()
                                self._resync = True
                        self._storage_error = error
        finally:
            if db is not None:
                db.close()

    def _reader(self):
        totals = None
        while not self._stop.is_set():
            self._refresh.wait()
            self._refresh.clear()
            with self._lock:
                key = self._requested
                dirty, self._dirty = self._dirty, set()
                if self._resync:
                    totals = None
                    self._resync = False
            if not key or self._stop.is_set():
                continue
            counts = error = None
            reason = 'event_counts_unavailable'
            try:
                if self._sessions is None:
                    counts = project_events(self.path, self._sessions, *key)
                    counts.pop('intervals', None)
                else:
                    if totals is None or totals.key != key:
                        totals = LiveTotals(*key)
                    counts = totals.refresh(self.path, self._sessions, dirty)
                    reason = totals.export_reason
            except (OSError, sqlite3.Error):
                totals = None
                error = reason = 'journal_unavailable' if self._sessions is not None else 'event_counts_unavailable'
            except Exception:
                totals = None
                error = 'event_counts_unavailable'
            with self._lock:
                if self._requested == key:
                    self._counts, self._read_error, self._export_reason = counts, error, reason
            self._stop.wait(1)
