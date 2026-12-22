"""Apply pinned counting snapshots in the existing frame transaction.

State, passage events, coverage and the caller's frame watermark commit together.
There is no secondary volatile counter and no retrospective track-row counting.
"""
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import batched
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert

from traffic_api.models import (CountingLine, PassageCoverageBucket, PassageEvent,
                               PassageSession, PassageTrackState, VehicleTrack)
from traffic_api.passage_engine import (VEHICLE_LABELS, _advance_validated, config_sha256,
                                       context_sha256, quarter_start, validate_context)


_BATCH_KEY = '_passage_batch'
# A normal transaction contains up to 100 frames. Also bound the number of
# retained line/track pairs for dense scenes and high track turnover.
_CHECKPOINT_ROWS = 4096
_SQL_ROWS = 256


def _instant(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError('Passage timestamps must include a time zone')
    return value.astimezone(timezone.utc)


def capture_context(session, camera_id):
    """Called once at explicit capture preparation; never starts a source."""
    lines = session.scalars(select(CountingLine).where(
        CountingLine.camera_id == camera_id, CountingLine.enabled.is_(True)
    ).order_by(CountingLine.id)).all()
    return validate_context({'version':1, 'lines':[
        {'id':str(line.id), 'config':line.config, 'config_sha256':line.config_sha256}
        for line in lines
    ]})


@dataclass
class _Checkpoints:
    sid: UUID
    camera_id: UUID
    context: dict
    digest: str
    states: dict = field(default_factory=dict)
    coverage: dict = field(default_factory=dict)

    def observe(self, line_id, bucket, timestamp):
        row = self.coverage.setdefault((line_id, bucket), {
            'session_id': self.sid, 'line_id': line_id, 'bucket_start': bucket,
            'frame_count': 0, 'first_frame_at': timestamp, 'last_frame_at': timestamp})
        row['frame_count'] += 1
        row['first_frame_at'] = min(row['first_frame_at'], timestamp)
        row['last_frame_at'] = max(row['last_frame_at'], timestamp)

    def flush(self, session):
        for rows in batched(self.states.values(), _SQL_ROWS):
            statement = insert(PassageTrackState).values(list(rows))
            session.execute(statement.on_conflict_do_update(
                index_elements=['session_id','line_id','source_track_id'],
                set_={'state':statement.excluded.state, 'last_seen_at':statement.excluded.last_seen_at}))
        for rows in batched(self.coverage.values(), _SQL_ROWS):
            statement = insert(PassageCoverageBucket).values(list(rows))
            new = statement.excluded
            session.execute(statement.on_conflict_do_update(
                index_elements=['session_id','line_id','bucket_start'],
                set_={'frame_count': PassageCoverageBucket.frame_count + new.frame_count,
                      'first_frame_at': func.least(PassageCoverageBucket.first_frame_at, new.first_frame_at),
                      'last_frame_at': func.greatest(PassageCoverageBucket.last_frame_at, new.last_frame_at)}))
        self.states.clear()
        self.coverage.clear()


@contextmanager
def replay_batch(session):
    """Share only uncommitted checkpoints in this writer transaction.

    A rollback, including one after a failed flush, cannot leak state to the
    next replay. Callers outside the writer keep immediate per-frame writes.
    """
    if _BATCH_KEY in session.info:
        raise RuntimeError('Nested passage replay batch')
    session.info[_BATCH_KEY] = None
    try:
        yield
        group = session.info[_BATCH_KEY]
        if group is not None:
            group.flush(session)
    finally:
        session.info.pop(_BATCH_KEY, None)


def end_session(session, session_id):
    group = session.info.get(_BATCH_KEY)
    if group is not None and group.sid == session_id:
        # Closing permanently drops active state, but never coverage.
        group.states.clear()
    session.execute(delete(PassageTrackState).where(PassageTrackState.session_id == session_id))


def _bind(session, sid, camera_id, context, digest):
    binding = session.get(PassageSession, sid)
    if binding is None:
        identities = [UUID(line['id']) for line in context['lines']]
        if identities:
            lines = session.scalars(select(CountingLine).where(CountingLine.id.in_(identities))).all()
            by_id = {str(line.id):line for line in lines}
            for snapshot in context['lines']:
                line = by_id.get(snapshot['id'])
                if (line is None or line.camera_id != camera_id
                        or line.config_sha256 != snapshot['config_sha256']
                        or config_sha256(line.config) != snapshot['config_sha256']):
                    raise ValueError('Counting snapshot does not match the bound camera/line revision')
        binding = PassageSession(session_id=sid, context=context, context_sha256=digest)
        session.add(binding)
        session.flush()
    elif binding.context_sha256 != digest or binding.context != context:
        raise ValueError('Counting configuration changed within an analysis session')
    return _Checkpoints(sid, camera_id, context, digest)


def apply_frame(session, event, *, tracks=None):
    raw_context = event.get('counting_context')
    if raw_context is None:
        return  # Historical outbox events were not captured for passage counting.
    context = validate_context(raw_context)
    sid, camera_id = UUID(event['session_id']), UUID(event['camera_id'])
    batching = _BATCH_KEY in session.info
    group = session.info[_BATCH_KEY] if batching else None
    if group is None or group.sid != sid:
        if group is not None:
            group.flush(session)
        group = _bind(session, sid, camera_id, context, context_sha256(context))
        if batching:
            session.info[_BATCH_KEY] = group
    elif group.context != context or group.camera_id != camera_id:
        raise ValueError('Counting configuration changed within an analysis session')
    if not context['lines']:
        return
    if (event.get('tracking') or {}).get('algorithm') not in ('motion_v1', 'motion_v2'):
        raise ValueError('Passage counting requires confirmed motion-tracker observations')
    timestamp = _instant(event['timestamp'])
    # Match the generic writer's existing last-observation-wins policy for a
    # malformed duplicate source ID. Never issue duplicate state upserts or
    # count a motor-vehicle observation superseded by a person/bicycle label.
    canonical = {obj['track_id']:obj for obj in event['objects']}
    objects = [obj for obj in canonical.values() if obj['label'] in VEHICLE_LABELS]
    source_ids = [obj['track_id'] for obj in objects]
    # Enforce the state table's positive-ID constraint even when a close
    # event in this batch makes it unnecessary to write the final state.
    if any(type(identity) is not int or identity <= 0 for identity in source_ids):
        raise ValueError('Passage source track IDs must be positive integers')
    line_ids = [UUID(line['id']) for line in context['lines']]
    # Every observed source advances all pinned lines together. Read prior
    # checkpoints once, even for tentative tracks awaiting confirmation.
    missing = [identity for identity in source_ids if (line_ids[0], identity) not in group.states]
    if missing:
        previous = session.scalars(select(PassageTrackState).where(
            PassageTrackState.session_id == sid, PassageTrackState.line_id.in_(line_ids),
            PassageTrackState.source_track_id.in_(missing)
        ).execution_options(populate_existing=True)).all()
        for row in previous:
            group.states[row.line_id, row.source_track_id] = {'state':row.state}
    if tracks is None:
        rows = session.scalars(select(VehicleTrack).where(
            VehicleTrack.session_id == sid, VehicleTrack.source_track_id.in_(source_ids),
            VehicleTrack.ended_at.is_(None)
        )).all() if source_ids else []
        tracks = {row.source_track_id:row for row in rows}
    event_values = []
    for snapshot in context['lines']:
        line_id, config = UUID(snapshot['id']), snapshot['config']
        group.observe(line_id, quarter_start(timestamp, config['timezone_name']), timestamp)
        for obj in objects:
            identity = obj['track_id']
            old_state = group.states.get((line_id, identity))
            new_state, crossed = _advance_validated(config, old_state['state'] if old_state else None,
                box=obj['box'], frame_id=event['frame_id'], timestamp=timestamp,
                confirmed=obj.get('confirmed', False))
            group.states[line_id, identity] = {'session_id':sid, 'line_id':line_id, 'source_track_id':identity,
                                               'state':new_state, 'last_seen_at':timestamp}
            if crossed:
                track = tracks.get(identity)
                if track is None or track.camera_id != camera_id:
                    raise ValueError('A confirmed passage requires its committed vehicle track')
                for crossing in crossed:
                    event_values.append({'id':uuid4(), 'camera_id':camera_id, 'session_id':sid,
                        'line_id':line_id, 'track_id':track.id, 'source_track_id':identity,
                        'crossing_index':crossing['crossing_index'], 'direction':crossing['direction'],
                        'crossed_at':_instant(crossing['crossed_at']),
                        'frame_before':crossing['frame_before'], 'frame_after':crossing['frame_after'],
                        'observed_label':obj['label'], 'context_sha256':group.digest})
    for rows in batched(event_values, _SQL_ROWS):
        # Deterministic ordinal/identity and frame watermark make outbox replay
        # idempotent. A real return passage has a NEW ordinal and is retained.
        session.execute(insert(PassageEvent).values(list(rows)).on_conflict_do_nothing(
            index_elements=['session_id','line_id','source_track_id','crossing_index']))
    ended = (event.get('tracking') or {}).get('ended_ids', [])
    if ended:
        for identity in ended:
            for line_id in line_ids:
                group.states.pop((line_id, identity), None)
        session.execute(delete(PassageTrackState).where(
            PassageTrackState.session_id == sid, PassageTrackState.source_track_id.in_(ended)))
    if not batching or len(group.states) >= _CHECKPOINT_ROWS:
        group.flush(session)
