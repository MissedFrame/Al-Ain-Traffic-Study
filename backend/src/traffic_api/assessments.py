"""Metadata-only model assessment persistence, called only by TrackWriter."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import Text, func, select, text
from sqlalchemy.dialects.postgresql import insert

from study_classification.contracts import (
    bounded_slug, canonical_uuid, validate_assessment, validate_provenance,
)
from traffic_api.models import (
    AssessmentContext, AssessmentDelivery, AssessmentQuarantine, CurrentStudyAssessment,
    StudyAssessment, StudyClass, StudyTaxonomy, VehicleTrack,
)

MAX_PENDING_ATTEMPTS = 3600
MAX_PENDING_ACTIVE_SECONDS = 3600.0
MAX_CONTEXT_CACHE = 256
MAX_PENDING_ROWS = 10_000
MAX_PENDING_BYTES = 64 * 1024 * 1024


def canonical_hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def normalize_context(*, camera_id, session_id, detector_model_version_id, bundle_id,
                      classifier_model_version, taxonomy_version, provenance):
    result = {key: str(value) for key, value in {
        "camera_id": camera_id, "session_id": session_id,
        "detector_model_version_id": detector_model_version_id, "bundle_id": bundle_id}.items()}
    for value in result.values():
        canonical_uuid(value)
    result.update(classifier_model_version=bounded_slug(classifier_model_version),
                  taxonomy_version=bounded_slug(taxonomy_version),
                  provenance=validate_provenance(provenance))
    return result


def validate_against_context(event, context):
    result = validate_assessment(event, expected_camera=context["camera_id"],
                                 expected_session=context["session_id"], expected_bundle=context["bundle_id"])
    for key in ("classifier_model_version", "taxonomy_version", "provenance"):
        if result[key] != context[key]:
            raise ValueError("Assessment differs from immutable registered context")
    return result


def _lock_context(session, camera, sid):
    # Serialize competing replay writers for the same producer session.
    key = int.from_bytes(hashlib.sha256(f"{camera}:{sid}".encode()).digest()[:8], "big", signed=True)
    session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})


def quarantine(session, event, reason):
    payload = event.get("assessment", event.get("context", event))
    raw_id = payload.get("event_id") if isinstance(payload, dict) else None
    try:
        event_id = UUID(raw_id) if raw_id else None
    except (ValueError, TypeError):
        event_id = None
    statement = insert(AssessmentQuarantine).values(
        event_id=event_id, payload_sha256=canonical_hash(payload), reason=reason[:128])
    session.execute(statement.on_conflict_do_nothing(constraint="uq_assessment_quarantine_payload_reason"))


def apply_context(session, context):
    context = normalize_context(**context)
    camera, sid = UUID(context["camera_id"]), UUID(context["session_id"])
    _lock_context(session, camera, sid)
    digest = canonical_hash(context)
    old = session.get(AssessmentContext, (camera, sid))
    if old is not None:
        if old.payload_sha256 != digest:
            raise ValueError("context_identity_conflict")
        return
    version = context["taxonomy_version"]
    taxonomy = session.get(StudyTaxonomy, version)
    if taxonomy is not None and taxonomy.sha256 != context["provenance"]["taxonomy_sha256"]:
        raise ValueError("taxonomy_version_hash_conflict")
    session.execute(insert(StudyTaxonomy).values(version=version, sha256=context["provenance"]["taxonomy_sha256"])
                    .on_conflict_do_nothing(index_elements=[StudyTaxonomy.version]))
    # A concurrent context using another session must also match the winning taxonomy.
    taxonomy = session.execute(select(StudyTaxonomy).where(StudyTaxonomy.version == version)
                               .execution_options(populate_existing=True)).scalar_one()
    if taxonomy.sha256 != context["provenance"]["taxonomy_sha256"]:
        raise ValueError("taxonomy_version_hash_conflict")
    for code in ("LV", "MV", "HV", "MC"):
        session.execute(insert(StudyClass).values(code=code).on_conflict_do_nothing())
    session.add(AssessmentContext(**{**context, "camera_id": camera, "session_id": sid,
        "bundle_id": UUID(context["bundle_id"]),
        "detector_model_version_id": UUID(context["detector_model_version_id"]), "payload_sha256": digest}))
    session.flush()


def apply_assessment(session, payload):
    payload = validate_assessment(payload)
    camera, sid = UUID(payload["camera_id"]), UUID(payload["session_id"])
    _lock_context(session, camera, sid)
    context = session.get(AssessmentContext, (camera, sid))
    if context is None:
        raise ValueError("assessment_context_not_registered")
    validate_against_context(payload, {
        "camera_id": str(context.camera_id), "session_id": str(context.session_id),
        "bundle_id": str(context.bundle_id), "classifier_model_version": context.classifier_model_version,
        "taxonomy_version": context.taxonomy_version, "provenance": context.provenance})
    digest = canonical_hash(payload)
    old = session.get(StudyAssessment, UUID(payload["event_id"]))
    if old is not None:
        if old.payload_sha256 != digest:
            raise ValueError("assessment_event_payload_conflict")
        return
    same_revision = session.execute(select(StudyAssessment.event_id).where(
        StudyAssessment.camera_id == camera, StudyAssessment.session_id == sid,
        StudyAssessment.assessment_revision == payload["assessment_revision"])).scalar_one_or_none()
    if same_revision is not None:
        raise ValueError("assessment_producer_revision_conflict")
    event = StudyAssessment(event_id=UUID(payload["event_id"]), camera_id=camera, session_id=sid,
        source_track_id=payload["source_track_id"], source_frame_id=payload["source_frame_id"],
        assessment_revision=payload["assessment_revision"], assessment_status=payload["assessment_status"],
        study_class=payload["study_class"], observed_label=payload["observed_label"],
        completed_at=datetime.fromisoformat(payload["completed_at"].replace("Z", "+00:00")),
        payload=payload, payload_sha256=digest)
    session.add(event)
    session.flush()
    delivery = AssessmentDelivery(event_id=event.event_id, state="pending", attempts=0, active_age_seconds=0)
    session.add(delivery)
    session.flush()
    if not _attach(session, event, delivery) and delivery.state == "pending":
        # Globally serialize pending admission, including competing writers.
        session.execute(text("SELECT pg_advisory_xact_lock(817315402691004)"))
        count, size = session.execute(select(func.count(), func.coalesce(func.sum(
            func.octet_length(StudyAssessment.payload.cast(Text))), 0))
            .join(AssessmentDelivery).where(AssessmentDelivery.state == "pending")).one()
        if count > MAX_PENDING_ROWS or size > MAX_PENDING_BYTES:
            delivery.state, delivery.reason = "expired", "missing_track_inbox_capacity_exceeded"
            session.flush()


def _attach(session, event, delivery):
    track = session.execute(select(VehicleTrack).where(
        VehicleTrack.camera_id == event.camera_id, VehicleTrack.session_id == event.session_id,
        VehicleTrack.source_track_id == event.source_track_id)).scalar_one_or_none()
    if track is None:
        return False
    context = session.get(AssessmentContext, (event.camera_id, event.session_id))
    if track.model_version_id != context.detector_model_version_id:
        delivery.state, delivery.reason = "expired", "track_detector_context_mismatch"
        return False
    delivery.track_id, delivery.state, delivery.reason = track.id, "attached", None
    statement = insert(CurrentStudyAssessment).values(track_id=track.id, event_id=event.event_id,
                                                     assessment_revision=event.assessment_revision)
    session.execute(statement.on_conflict_do_update(index_elements=[CurrentStudyAssessment.track_id],
        set_={"event_id": statement.excluded.event_id, "assessment_revision": statement.excluded.assessment_revision},
        where=CurrentStudyAssessment.assessment_revision < statement.excluded.assessment_revision))
    return True


def resolve_pending(session, limit=100):
    now = datetime.now(timezone.utc)
    rows = session.execute(select(AssessmentDelivery, StudyAssessment).join(StudyAssessment)
        .where(AssessmentDelivery.state == "pending", AssessmentDelivery.checked_at <= now)
        .order_by(AssessmentDelivery.checked_at, AssessmentDelivery.event_id).limit(limit)
        .with_for_update(skip_locked=True, of=AssessmentDelivery)).all()
    for delivery, event in rows:
        if _attach(session, event, delivery) or delivery.state != "pending":
            continue
        # Count only committed, connected lookup attempts; cap elapsed accrual
        # so a DB outage cannot consume the pending event's active-age budget.
        elapsed = max(0.0, (now - delivery.checked_at).total_seconds())
        delivery.active_age_seconds += min(1.0, elapsed)
        delivery.attempts += 1
        delivery.checked_at = now + timedelta(seconds=1)
        if delivery.attempts >= MAX_PENDING_ATTEMPTS or delivery.active_age_seconds >= MAX_PENDING_ACTIVE_SECONDS:
            delivery.state, delivery.reason = "expired", "missing_track_retry_budget_exhausted"
    session.flush()


def database_health(session):
    states = dict(session.execute(select(AssessmentDelivery.state, func.count()).group_by(AssessmentDelivery.state)).all())
    pending_bytes, oldest = session.execute(select(func.coalesce(func.sum(func.octet_length(StudyAssessment.payload.cast(Text))), 0),
        func.min(StudyAssessment.created_at)).join(AssessmentDelivery).where(AssessmentDelivery.state == "pending")).one()
    return {"postgres_persisted": session.scalar(select(func.count()).select_from(StudyAssessment)),
        "deferred_count": states.get("pending", 0), "deferred_bytes": int(pending_bytes),
        "expired_count": states.get("expired", 0), "attached_count": states.get("attached", 0),
        "quarantine_count": session.scalar(select(func.count()).select_from(AssessmentQuarantine)),
        "oldest_deferred_age_seconds": max(0.0, (datetime.now(timezone.utc)-oldest).total_seconds()) if oldest else None}


def latest_for_tracks(session, track_ids):
    """One grouped page lookup, exposing only bounded P4 model metadata."""
    ids = list(track_ids)
    if not ids:
        return {}
    rows = session.execute(select(CurrentStudyAssessment.track_id, StudyAssessment)
        .join(StudyAssessment, StudyAssessment.event_id == CurrentStudyAssessment.event_id)
        .where(CurrentStudyAssessment.track_id.in_(ids))).all()
    keys = ("event_id", "assessment_revision", "assessment_status", "study_class", "confidence",
            "probabilities", "class_order", "classifier_model_version", "taxonomy_version", "bundle_id",
            "evidence_count", "source_frame_id", "source_occurred_at", "completed_at", "reason")
    return {track_id: {key: event.payload[key] for key in keys} for track_id, event in rows}
