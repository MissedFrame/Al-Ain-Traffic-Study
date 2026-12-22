"""Attributed prototype assignments, separate from immutable model predictions.

Services flush but never commit: the API or caller owns transaction rollback.
An actor is a declared label, never an authenticated person or ground truth.
"""
from __future__ import annotations

from dataclasses import dataclass
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import re
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from study_tools.contracts import canonical
from traffic_api.models import OperatorReview, PassageEvent, TurningEvent, VehicleTrack

CLASSES = frozenset({'LV', 'MV', 'HV', 'MC'})
ENTRY_ORIGINS = frozenset({'operator_entry', 'automated_walkthrough', 'synthetic_fixture'})
AUTOMATED_ACTOR = 'Automated prototype walkthrough'
_FIELDS = {'schema_version', 'operation_id', 'expected_revision', 'target_identity_sha256',
           'study_class', 'actor', 'entry_origin', 'reason'}


@dataclass(frozen=True)
class ReviewScope:
    camera_ids: frozenset[UUID]
    session_ids: frozenset[UUID]

    def __post_init__(self):
        for values in (self.camera_ids, self.session_ids):
            if not isinstance(values, frozenset) or any(not isinstance(value, UUID) for value in values):
                raise ValueError('Review scope requires explicit UUID sets')


class ReviewError(ValueError):
    def __init__(self, status_code: int, code: str):
        super().__init__(code)
        self.status_code, self.code = status_code, code


def _invalid():
    return ReviewError(422, 'invalid_review_request')


def _digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def _uuid(value):
    if not isinstance(value, str):
        raise _invalid()
    try: result = UUID(value)
    except (ValueError, AttributeError): raise _invalid() from None
    if str(result) != value:
        raise _invalid()
    return result


def validate_review_request(payload: object) -> dict:
    if type(payload) is not dict or set(payload) != _FIELDS:
        raise _invalid()
    if type(payload['schema_version']) is not int or payload['schema_version'] != 1:
        raise _invalid()
    _uuid(payload['operation_id'])
    revision = payload['expected_revision']
    if type(revision) is not int or not 0 <= revision <= 2**63 - 2:
        raise _invalid()
    if not isinstance(payload['target_identity_sha256'], str) or not re.fullmatch('[0-9a-f]{64}', payload['target_identity_sha256']):
        raise _invalid()
    if payload['study_class'] is not None and (not isinstance(payload['study_class'], str) or payload['study_class'] not in CLASSES):
        raise _invalid()
    if not isinstance(payload['entry_origin'], str) or payload['entry_origin'] not in ENTRY_ORIGINS:
        raise _invalid()
    result = dict(payload)
    for key, maximum in (('actor', 120), ('reason', 1024)):
        value = payload[key]
        if not isinstance(value, str) or not 1 <= len(value) <= maximum or not value.strip() or '\x00' in value:
            raise _invalid()
        try: value.encode('utf-8')
        except UnicodeError: raise _invalid() from None
        result[key] = value.strip()
    if not result['actor'].isprintable():
        raise _invalid()
    if result['entry_origin'] == 'automated_walkthrough' and result['actor'] != AUTOMATED_ACTOR:
        raise _invalid()
    return result


def _target(session: Session, track_id: UUID, scope: ReviewScope, *, write: bool):
    if not isinstance(scope, ReviewScope) or not scope.camera_ids or not scope.session_ids:
        raise ReviewError(404, 'track_not_found')
    if not isinstance(track_id, UUID):
        raise _invalid()
    statement = select(VehicleTrack).where(VehicleTrack.id == track_id,
        VehicleTrack.camera_id.in_(scope.camera_ids), VehicleTrack.session_id.in_(scope.session_ids))
    # Reads retain a consistent head/history while assignments lock exclusively.
    statement = statement.with_for_update(read=not write)
    track = session.scalar(statement)
    if track is None:
        raise ReviewError(404, 'track_not_found')
    identity = _target_identity(track)
    return track, identity, _digest(identity)


def _target_identity(track):
    identity = {'track_id': str(track.id), 'camera_id': str(track.camera_id),
        'session_id': str(track.session_id) if track.session_id is not None else None,
        'source_track_id': track.source_track_id,
        'detector_model_id': str(track.model_version_id) if track.model_version_id is not None else None}
    return identity


def _head(session, track_id):
    return session.scalar(select(OperatorReview).where(OperatorReview.track_id == track_id)
        .order_by(OperatorReview.review_revision.desc()).limit(1))


def _review(row):
    stamp = row.recorded_at
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ReviewError(503, 'review_storage_unavailable')
    return {'schema_version': row.schema_version, 'operation_id': str(row.operation_id),
        'track_id': str(row.track_id), 'review_revision': row.review_revision,
        'canonical_request_sha256': row.canonical_request_sha256,
        'target_identity': deepcopy(row.target_identity), 'target_identity_sha256': row.target_identity_sha256,
        'study_class': row.study_class, 'status': row.status, 'actor': row.actor,
        'entry_origin': row.entry_origin, 'reason': row.reason,
        'recorded_at': stamp.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z'),
        'observed_label': row.observed_label, 'test_only': row.test_only, 'field_accepted': row.field_accepted}


def _review_head_view(track, identity, identity_hash, head):
    return {'target': {**identity, 'target_identity_sha256': identity_hash, 'observed_label': track.observed_label},
        'current_review': _review(head) if head is not None else None,
        'head_revision': head.review_revision if head is not None else 0}


def get_review_queue_heads(session: Session, tracks: list[VehicleTrack]) -> list[dict]:
    """Read only the latest heads for an already-admitted, bounded track page."""
    if not tracks:
        return []
    if len(tracks) > 100:
        raise _invalid()
    revisions = (select(OperatorReview.track_id, func.max(OperatorReview.review_revision).label('revision'))
                 .where(OperatorReview.track_id.in_([track.id for track in tracks]))
                 .group_by(OperatorReview.track_id).subquery())
    heads = {head.track_id: head for head in session.scalars(
        select(OperatorReview).join(revisions, (revisions.c.track_id == OperatorReview.track_id) &
                                   (revisions.c.revision == OperatorReview.review_revision)))}
    result = []
    for track in tracks:
        identity = _target_identity(track)
        result.append(_review_head_view(track, identity, _digest(identity), heads.get(track.id)))
    return result


def review_queue_page(db, page, camera_id, session_id):
    """Return scoped heads and event counts for one pre-authorized track page."""
    if any(t.camera_id != camera_id or t.session_id != session_id for t in page):
        raise _invalid()
    items = get_review_queue_heads(db, page)
    if page:
        ids = [track.id for track in page]
        for name, model in (('persisted_passages', PassageEvent), ('persisted_turns', TurningEvent)):
            counts = dict(db.execute(select(model.track_id, func.count()).where(
                model.track_id.in_(ids), model.camera_id == camera_id, model.session_id == session_id)
                .group_by(model.track_id)).all())
            for item, track_id in zip(items, ids):
                item[name] = counts.get(track_id, 0)
    return items


def get_review_history(session: Session, track_id: UUID, scope: ReviewScope, *,
                       limit: int = 25, before_revision: int | None = None) -> dict:
    if type(limit) is not int or not 1 <= limit <= 100 or (before_revision is not None and
            (type(before_revision) is not int or not 1 <= before_revision < 2**63)):
        raise _invalid()
    track, identity, identity_hash = _target(session, track_id, scope, write=False)
    head = _head(session, track_id)
    statement = select(OperatorReview).where(OperatorReview.track_id == track_id)
    if before_revision is not None:
        statement = statement.where(OperatorReview.review_revision < before_revision)
    rows = session.scalars(statement.order_by(OperatorReview.review_revision.desc()).limit(limit + 1)).all()
    page = rows[:limit]
    return {**_review_head_view(track, identity, identity_hash, head),
        'items': [_review(row) for row in page],
        'next_before_revision': page[-1].review_revision if len(rows) > limit and page else None}


def assign_review(session: Session, track_id: UUID, request: dict, scope: ReviewScope) -> dict:
    payload = validate_review_request(request)
    track, identity, identity_hash = _target(session, track_id, scope, write=True)
    if payload['target_identity_sha256'] != identity_hash:
        raise ReviewError(409, 'review_identity_conflict')
    request_hash = _digest({'track_id': str(track_id), **payload})
    prior = session.get(OperatorReview, UUID(payload['operation_id']))
    head = _head(session, track_id)
    revision = head.review_revision if head is not None else 0
    if prior is not None:
        if prior.track_id != track_id or prior.canonical_request_sha256 != request_hash:
            raise ReviewError(409, 'review_operation_conflict')
        return {'review': _review(prior), 'reattached': True, 'head_revision': revision}
    if payload['expected_revision'] != revision:
        raise ReviewError(409, 'review_revision_conflict')
    row = OperatorReview(operation_id=UUID(payload['operation_id']), track_id=track_id,
        review_revision=revision + 1, schema_version=1, canonical_request_sha256=request_hash,
        target_identity=identity, target_identity_sha256=identity_hash,
        study_class=payload['study_class'], status='assigned' if payload['study_class'] is not None else 'unresolved',
        actor=payload['actor'], entry_origin=payload['entry_origin'], reason=payload['reason'],
        recorded_at=datetime.now(timezone.utc), observed_label=track.observed_label,
        test_only=True, field_accepted=False)
    session.add(row)
    try: session.flush()
    except IntegrityError as error:
        constraint = getattr(getattr(error.orig, 'diag', None), 'constraint_name', None)
        code = 'review_revision_conflict' if constraint == 'uq_operator_review_track_revision' else 'review_operation_conflict'
        raise ReviewError(409, code) from None
    return {'review': _review(row), 'reattached': False, 'head_revision': revision + 1}
