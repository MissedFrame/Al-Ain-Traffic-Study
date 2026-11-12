"""Apply pinned counting snapshots in the existing frame transaction.

State, passage events, coverage and the caller's frame watermark commit together.
There is no secondary volatile counter and no retrospective track-row counting.
"""
from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert

from traffic_api.models import (CountingLine, PassageCoverageBucket, PassageEvent,
                               PassageSession, PassageTrackState, VehicleTrack)
from traffic_api.passage_engine import (VEHICLE_LABELS, advance, config_sha256,
                                       context_sha256, quarter_start, validate_context)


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


def end_session(session, session_id):
    session.execute(delete(PassageTrackState).where(PassageTrackState.session_id == session_id))


def apply_frame(session, event):
    raw_context = event.get('counting_context')
    if raw_context is None:
        return  # Historical outbox events were not captured for passage counting.
    context = validate_context(raw_context)
    digest = context_sha256(context)
    sid, camera_id = UUID(event['session_id']), UUID(event['camera_id'])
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
    line_ids = [UUID(line['id']) for line in context['lines']]
    states = session.scalars(select(PassageTrackState).where(
        PassageTrackState.session_id == sid, PassageTrackState.line_id.in_(line_ids),
        PassageTrackState.source_track_id.in_(source_ids)
    )).all() if source_ids else []
    states = {(row.line_id, row.source_track_id):row for row in states}
    tracks = session.scalars(select(VehicleTrack).where(
        VehicleTrack.session_id == sid, VehicleTrack.source_track_id.in_(source_ids),
        VehicleTrack.ended_at.is_(None)
    )).all() if source_ids else []
    tracks = {row.source_track_id:row for row in tracks}
    state_values, event_values = [], []
    for snapshot in context['lines']:
        line_id, config = UUID(snapshot['id']), snapshot['config']
        coverage = insert(PassageCoverageBucket).values(
            session_id=sid, line_id=line_id, bucket_start=quarter_start(timestamp, config['timezone_name']),
            frame_count=1, first_frame_at=timestamp, last_frame_at=timestamp)
        coverage = coverage.on_conflict_do_update(
            index_elements=['session_id','line_id','bucket_start'],
            set_={'frame_count':PassageCoverageBucket.frame_count+1,
                  'first_frame_at':func.least(PassageCoverageBucket.first_frame_at, timestamp),
                  'last_frame_at':func.greatest(PassageCoverageBucket.last_frame_at, timestamp)})
        session.execute(coverage)
        for obj in objects:
            identity = obj['track_id']
            old_state = states.get((line_id, identity))
            new_state, crossed = advance(config, old_state.state if old_state else None,
                box=obj['box'], frame_id=event['frame_id'], timestamp=timestamp,
                confirmed=obj.get('confirmed', False))
            state_values.append({'session_id':sid, 'line_id':line_id, 'source_track_id':identity,
                                 'state':new_state, 'last_seen_at':timestamp})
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
                        'observed_label':obj['label'], 'context_sha256':digest})
    if state_values:
        statement = insert(PassageTrackState).values(state_values)
        session.execute(statement.on_conflict_do_update(
            index_elements=['session_id','line_id','source_track_id'],
            set_={'state':statement.excluded.state, 'last_seen_at':statement.excluded.last_seen_at}))
    if event_values:
        # Deterministic ordinal/identity and frame watermark make outbox replay
        # idempotent. A real return passage has a NEW ordinal and is retained.
        session.execute(insert(PassageEvent).values(event_values).on_conflict_do_nothing(
            index_elements=['session_id','line_id','source_track_id','crossing_index']))
    ended = (event.get('tracking') or {}).get('ended_ids', [])
    if ended:
        session.execute(delete(PassageTrackState).where(
            PassageTrackState.session_id == sid, PassageTrackState.source_track_id.in_(ended)))
