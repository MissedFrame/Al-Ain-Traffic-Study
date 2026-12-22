from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
    func,
    DDL,
    event,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class Site(TimestampMixin, Base):
    __tablename__ = "sites"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(160), unique=True, nullable=False)
    timezone_name: Mapped[str] = mapped_column(String(64), default="Asia/Dubai", nullable=False)


class Camera(TimestampMixin, Base):
    __tablename__ = "cameras"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    site_id: Mapped[UUID] = mapped_column(ForeignKey("sites.id", ondelete="RESTRICT"), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    media_path: Mapped[str] = mapped_column(String(160), unique=True, nullable=False)
    credential_ref: Mapped[str | None] = mapped_column(String(160))
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    __table_args__ = (
        UniqueConstraint("site_id", "name", name="uq_camera_site_name"),
        Index(
            "uq_camera_active_singleton",
            "is_active",
            unique=True,
            postgresql_where=(is_active.is_(True)),
        ),
    )


class VehicleClass(TimestampMixin, Base):
    __tablename__ = "vehicle_classes"

    code: Mapped[str] = mapped_column(String(24), primary_key=True)
    label: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)


class ModelVersion(TimestampMixin, Base):
    __tablename__ = "model_versions"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    version: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
    weights_ref: Mapped[str] = mapped_column(String(300), nullable=False)
    weights_sha256: Mapped[str | None] = mapped_column(String(64))
    license_id: Mapped[str] = mapped_column(String(80), nullable=False)
    settings: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)


class CameraCalibration(TimestampMixin, Base):
    __tablename__ = "camera_calibrations"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    camera_id: Mapped[UUID] = mapped_column(ForeignKey("cameras.id", ondelete="RESTRICT"), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    effective_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    effective_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    geometry: Mapped[dict] = mapped_column(JSONB, nullable=False)
    verified_by: Mapped[str | None] = mapped_column(String(160))
    __table_args__ = (UniqueConstraint("camera_id", "version", name="uq_calibration_camera_version"),)


class MovementDefinition(TimestampMixin, Base):
    __tablename__ = "movement_definitions"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    camera_id: Mapped[UUID] = mapped_column(ForeignKey("cameras.id", ondelete="RESTRICT"), nullable=False)
    movement_key: Mapped[str] = mapped_column(String(80), nullable=False)
    label: Mapped[str] = mapped_column(String(160), nullable=False)
    direction: Mapped[str] = mapped_column(String(80), nullable=False)
    geometry: Mapped[dict] = mapped_column(JSONB, nullable=False)
    __table_args__ = (UniqueConstraint("camera_id", "movement_key", name="uq_movement_camera_key"),)


class RecordingSegment(Base):
    __tablename__ = "recording_segments"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    camera_id: Mapped[UUID] = mapped_column(ForeignKey("cameras.id", ondelete="RESTRICT"), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    relative_path: Mapped[str] = mapped_column(String(500), unique=True, nullable=False)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    sha256: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(24), default="recording", nullable=False)
    __table_args__ = (Index("ix_recording_camera_started", "camera_id", "started_at"),)


class VehicleTrack(Base):
    __tablename__ = "vehicle_tracks"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    camera_id: Mapped[UUID] = mapped_column(ForeignKey("cameras.id", ondelete="RESTRICT"), nullable=False)
    session_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("analysis_sessions.id", ondelete="RESTRICT")
    )
    source_track_id: Mapped[int | None] = mapped_column(BigInteger)
    model_version_id: Mapped[UUID] = mapped_column(ForeignKey("model_versions.id", ondelete="RESTRICT"), nullable=False)
    vehicle_class_code: Mapped[str] = mapped_column(ForeignKey("vehicle_classes.code", ondelete="RESTRICT"), nullable=False)
    observed_label: Mapped[str | None] = mapped_column(String(24))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    observation_count: Mapped[int] = mapped_column(BigInteger, nullable=False, default=1)
    missed_frame_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    first_frame_id: Mapped[int | None] = mapped_column(BigInteger)
    last_frame_id: Mapped[int | None] = mapped_column(BigInteger)
    last_box: Mapped[dict | None] = mapped_column(JSONB)
    end_reason: Mapped[str | None] = mapped_column(String(48))
    confidence: Mapped[float | None] = mapped_column(Float)
    trajectory_ref: Mapped[str | None] = mapped_column(String(500))
    __table_args__ = (
        UniqueConstraint("camera_id", "session_id", "source_track_id", name="uq_track_session_source_id"),
        CheckConstraint(
            "observed_label IS NULL OR observed_label IN ('person','bicycle','car','motorcycle','bus','truck')",
            name="ck_track_observed_label",
        ),
        CheckConstraint("observation_count > 0", name="ck_track_observation_count_positive"),
        Index("ix_track_camera_started", "camera_id", "started_at"),
        # Keep an all-history index for the session FK and reports. The writer
        # can find just open tracks without indexing a timestamp that changes
        # on every observed frame.
        Index("ix_track_session", "session_id"),
        Index("ix_track_open_session_source", "session_id", "source_track_id",
              postgresql_where=ended_at.is_(None)),
    )


class MovementEvent(Base):
    __tablename__ = "movement_events"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    track_id: Mapped[UUID] = mapped_column(ForeignKey("vehicle_tracks.id", ondelete="RESTRICT"), nullable=False)
    movement_id: Mapped[UUID] = mapped_column(ForeignKey("movement_definitions.id", ondelete="RESTRICT"), nullable=False)
    calibration_id: Mapped[UUID | None] = mapped_column(ForeignKey("camera_calibrations.id", ondelete="RESTRICT"))
    crossed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    speed_kmh: Mapped[float | None] = mapped_column(Float)
    speed_valid: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    quality_note: Mapped[str | None] = mapped_column(String(240))
    __table_args__ = (
        UniqueConstraint("track_id", "movement_id", name="uq_event_track_movement"),
        CheckConstraint("speed_kmh IS NULL OR speed_kmh >= 0", name="ck_event_speed_nonnegative"),
        Index("ix_event_crossed_at", "crossed_at"),
    )


class IntervalAggregate(Base):
    __tablename__ = "interval_aggregates"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    movement_id: Mapped[UUID] = mapped_column(ForeignKey("movement_definitions.id", ondelete="RESTRICT"), nullable=False)
    vehicle_class_code: Mapped[str] = mapped_column(ForeignKey("vehicle_classes.code", ondelete="RESTRICT"), nullable=False)
    bucket_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    interval_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    count: Mapped[int] = mapped_column(Integer, nullable=False)
    mean_speed_kmh: Mapped[float | None] = mapped_column(Float)
    p85_speed_kmh: Mapped[float | None] = mapped_column(Float)
    source_event_count: Mapped[int] = mapped_column(Integer, nullable=False)
    qa_status: Mapped[str] = mapped_column(String(24), default="pending", nullable=False)
    __table_args__ = (
        UniqueConstraint("movement_id", "vehicle_class_code", "bucket_start", "interval_seconds", name="uq_aggregate_bucket"),
        CheckConstraint("interval_seconds > 0", name="ck_aggregate_interval_positive"),
        CheckConstraint("count >= 0", name="ck_aggregate_count_nonnegative"),
        Index("ix_aggregate_bucket", "bucket_start"),
    )


class CameraHealthEvent(Base):
    __tablename__ = "camera_health_events"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    camera_id: Mapped[UUID] = mapped_column(ForeignKey("cameras.id", ondelete="RESTRICT"), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    event_type: Mapped[str] = mapped_column(String(48), nullable=False)
    details: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    __table_args__ = (Index("ix_health_camera_time", "camera_id", "occurred_at"),)


class AnalysisSession(Base):
    __tablename__ = "analysis_sessions"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    camera_id: Mapped[UUID] = mapped_column(ForeignKey("cameras.id", ondelete="RESTRICT"), nullable=False)
    model_version_id: Mapped[UUID] = mapped_column(
        ForeignKey("model_versions.id", ondelete="RESTRICT"), nullable=False
    )
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_frame_id: Mapped[int | None] = mapped_column(BigInteger)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    end_reason: Mapped[str | None] = mapped_column(String(48))
    __table_args__ = (Index("ix_session_camera_started", "camera_id", "started_at"),)


class SpeedMeasurement(Base):
    """One immutable experimental section traversal, with its complete evidence."""
    __tablename__ = 'speed_measurements'
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    camera_id: Mapped[UUID] = mapped_column(ForeignKey('cameras.id',ondelete='RESTRICT'),nullable=False)
    session_id: Mapped[UUID] = mapped_column(ForeignKey('analysis_sessions.id',ondelete='RESTRICT'),nullable=False)
    source_track_id: Mapped[int] = mapped_column(BigInteger,nullable=False)
    source_epoch: Mapped[str] = mapped_column(String(256),nullable=False)
    calibration_id: Mapped[str] = mapped_column(String(256),nullable=False)
    calculation_sha256: Mapped[str] = mapped_column(String(64),nullable=False)
    direction: Mapped[str] = mapped_column(String(12),nullable=False)
    observed_label: Mapped[str] = mapped_column(String(24),nullable=False)
    speed_kmh: Mapped[float] = mapped_column(Float,nullable=False)
    elapsed_seconds: Mapped[float] = mapped_column(Float,nullable=False)
    payload_sha256: Mapped[str] = mapped_column(String(64),nullable=False)
    evidence: Mapped[dict] = mapped_column(JSONB,nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),server_default=func.now(),nullable=False)
    observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),nullable=True)
    observation_timing: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True),nullable=True)
    observation_timing_sha256: Mapped[str | None] = mapped_column(String(64),nullable=True)
    __table_args__ = (
        CheckConstraint("(observed_at IS NULL AND observation_timing IS NULL AND observation_timing_sha256 IS NULL) OR (observed_at IS NOT NULL AND observation_timing IS NOT NULL AND observation_timing_sha256 IS NOT NULL AND COALESCE(jsonb_typeof(observation_timing) = 'object' AND observation_timing->'schema_version' = '1'::jsonb AND observation_timing ?& ARRAY['schema_version','measurement_id','payload_sha256','camera_id','session_id','source_epoch','observation_anchor','anchor_sha256','selected_instant','selected_source_seconds_rational','observed_at','precision'] AND jsonb_typeof(observation_timing->'observation_anchor') = 'object' AND (observation_timing->'observation_anchor') ?& ARRAY['schema_version','epoch','anchor_pts','time_base_num','time_base_den','anchor_utc','origin_kind','mapping_method'] AND observation_timing_sha256 ~ '^[0-9a-f]{64}$' AND observation_timing->>'anchor_sha256' ~ '^[0-9a-f]{64}$', FALSE))",name='ck_speed_observation_timing'),
        Index('ix_speed_camera_observed','camera_id','observed_at','id',postgresql_where=observed_at.is_not(None)),
        Index('ix_speed_camera_unknown_created','camera_id','created_at','id',postgresql_where=observed_at.is_(None)),
        Index('ix_speed_camera_session_calculation','camera_id','session_id','calculation_sha256'),
        CheckConstraint("direction IN ('a_to_b','b_to_a')",name='ck_speed_direction'),
        CheckConstraint("observed_label IN ('car','motorcycle','bus','truck')",name='ck_speed_vehicle'),
        CheckConstraint('source_track_id > 0 AND speed_kmh > 0 AND elapsed_seconds > 0',name='ck_speed_positive'),
        CheckConstraint("evidence->>'field_accepted' = 'false' AND evidence->>'test_only' = 'true'",name='ck_speed_experimental'),
    )


class CountingLine(Base):
    __tablename__ = "counting_lines"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    camera_id: Mapped[UUID] = mapped_column(ForeignKey("cameras.id", ondelete="RESTRICT"), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    config: Mapped[dict] = mapped_column(JSONB, nullable=False)
    config_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    __table_args__ = (
        UniqueConstraint("camera_id", "name", "version", name="uq_counting_line_version"),
        Index("uq_counting_line_enabled_name", "camera_id", "name", unique=True,
              postgresql_where=enabled.is_(True)),
        CheckConstraint("version > 0", name="ck_counting_line_version_positive"),
    )


class PassageSession(Base):
    __tablename__ = "passage_sessions"
    session_id: Mapped[UUID] = mapped_column(ForeignKey("analysis_sessions.id", ondelete="RESTRICT"), primary_key=True)
    context: Mapped[dict] = mapped_column(JSONB, nullable=False)
    context_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class PassageTrackState(Base):
    __tablename__ = "passage_track_states"
    session_id: Mapped[UUID] = mapped_column(ForeignKey("analysis_sessions.id", ondelete="RESTRICT"), primary_key=True)
    line_id: Mapped[UUID] = mapped_column(ForeignKey("counting_lines.id", ondelete="RESTRICT"), primary_key=True)
    source_track_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    state: Mapped[dict] = mapped_column(JSONB, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    __table_args__ = (CheckConstraint("source_track_id > 0", name="ck_passage_state_source_positive"),)


class PassageEvent(Base):
    __tablename__ = "passage_events"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    camera_id: Mapped[UUID] = mapped_column(ForeignKey("cameras.id", ondelete="RESTRICT"), nullable=False)
    session_id: Mapped[UUID] = mapped_column(ForeignKey("analysis_sessions.id", ondelete="RESTRICT"), nullable=False)
    line_id: Mapped[UUID] = mapped_column(ForeignKey("counting_lines.id", ondelete="RESTRICT"), nullable=False)
    track_id: Mapped[UUID] = mapped_column(ForeignKey("vehicle_tracks.id", ondelete="RESTRICT"), nullable=False)
    source_track_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    crossing_index: Mapped[int] = mapped_column(Integer, nullable=False)
    direction: Mapped[str] = mapped_column(String(32), nullable=False)
    crossed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    frame_before: Mapped[int] = mapped_column(BigInteger, nullable=False)
    frame_after: Mapped[int] = mapped_column(BigInteger, nullable=False)
    observed_label: Mapped[str] = mapped_column(String(24), nullable=False)
    context_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    __table_args__ = (
        UniqueConstraint("session_id", "line_id", "source_track_id", "crossing_index", name="uq_passage_crossing"),
        Index("ix_passage_line_crossed", "line_id", "crossed_at"),
        CheckConstraint("source_track_id > 0 AND crossing_index > 0", name="ck_passage_identity_positive"),
        CheckConstraint("frame_before >= 0 AND frame_after > frame_before", name="ck_passage_frame_order"),
        CheckConstraint("direction IN ('negative_to_positive','positive_to_negative')", name="ck_passage_direction"),
        CheckConstraint("observed_label IN ('car','motorcycle','bus','truck')", name="ck_passage_label"),
    )


class PassageCoverageBucket(Base):
    __tablename__ = "passage_coverage_buckets"
    session_id: Mapped[UUID] = mapped_column(ForeignKey("analysis_sessions.id", ondelete="RESTRICT"), primary_key=True)
    line_id: Mapped[UUID] = mapped_column(ForeignKey("counting_lines.id", ondelete="RESTRICT"), primary_key=True)
    bucket_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    frame_count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    first_frame_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_frame_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    __table_args__ = (
        Index("ix_passage_coverage_line_bucket", "line_id", "bucket_start"),
        CheckConstraint("frame_count > 0", name="ck_passage_coverage_frames_positive"),
        CheckConstraint("last_frame_at >= first_frame_at", name="ck_passage_coverage_time_order"),
    )


class StudyClass(Base):
    """Separate study vocabulary; never changes vehicle_classes."""
    __tablename__ = "study_classes"
    code: Mapped[str] = mapped_column(String(2), primary_key=True)
    __table_args__ = (CheckConstraint("code IN ('LV','MV','HV','MC')", name="ck_study_class_code"),)


class StudyTaxonomy(Base):
    __tablename__ = "study_taxonomies"
    version: Mapped[str] = mapped_column(String(128), primary_key=True)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class AssessmentContext(Base):
    """Trusted ready bundle pinned before any frame or AnalysisSession exists."""
    __tablename__ = "assessment_contexts"
    camera_id: Mapped[UUID] = mapped_column(ForeignKey("cameras.id", ondelete="RESTRICT"), primary_key=True)
    session_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    detector_model_version_id: Mapped[UUID] = mapped_column(ForeignKey("model_versions.id", ondelete="RESTRICT"), nullable=False)
    bundle_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    classifier_model_version: Mapped[str] = mapped_column(String(128), nullable=False)
    taxonomy_version: Mapped[str] = mapped_column(ForeignKey("study_taxonomies.version", ondelete="RESTRICT"), nullable=False)
    provenance: Mapped[dict] = mapped_column(JSONB, nullable=False)
    payload_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class StudyAssessment(Base):
    """Immutable producer event history, including events awaiting a track."""
    __tablename__ = "study_assessments"
    event_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    camera_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    session_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    source_track_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source_frame_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    assessment_revision: Mapped[int] = mapped_column(BigInteger, nullable=False)
    assessment_status: Mapped[str] = mapped_column(String(24), nullable=False)
    study_class: Mapped[str | None] = mapped_column(ForeignKey("study_classes.code", ondelete="RESTRICT"))
    observed_label: Mapped[str] = mapped_column(String(24), nullable=False)
    completed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    payload_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    __table_args__ = (
        ForeignKeyConstraint(["camera_id", "session_id"], ["assessment_contexts.camera_id", "assessment_contexts.session_id"], ondelete="RESTRICT"),
        UniqueConstraint("camera_id", "session_id", "assessment_revision", name="uq_assessment_producer_revision"),
        CheckConstraint("assessment_status IN ('pending','classified','unknown','review_required','not_applicable','error')", name="ck_assessment_status"),
        CheckConstraint("(assessment_status = 'classified' AND study_class IS NOT NULL) OR (assessment_status <> 'classified' AND study_class IS NULL)", name="ck_assessment_status_class"),
        CheckConstraint("(observed_label IN ('person','bicycle') AND assessment_status = 'not_applicable') OR (observed_label IN ('car','motorcycle','bus','truck') AND assessment_status <> 'not_applicable')", name="ck_assessment_generic_applicability"),
        CheckConstraint("assessment_revision > 0 AND source_track_id > 0 AND source_frame_id >= 0", name="ck_assessment_identity_positive"),
        CheckConstraint("octet_length(payload::text) <= 32768", name="ck_assessment_payload_bounded"),
        Index("ix_assessment_camera_session_track", "camera_id", "session_id", "source_track_id"),
    )


class AssessmentDelivery(Base):
    """Mutable attachment state; the prediction itself remains immutable."""
    __tablename__ = "assessment_deliveries"
    event_id: Mapped[UUID] = mapped_column(ForeignKey("study_assessments.event_id", ondelete="RESTRICT"), primary_key=True)
    track_id: Mapped[UUID | None] = mapped_column(ForeignKey("vehicle_tracks.id", ondelete="RESTRICT"))
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    active_age_seconds: Mapped[float] = mapped_column(Float, nullable=False, default=0)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(128))
    __table_args__ = (
        CheckConstraint("state IN ('pending','attached','expired')", name="ck_assessment_delivery_state"),
        CheckConstraint("(state = 'attached' AND track_id IS NOT NULL) OR (state <> 'attached' AND track_id IS NULL)", name="ck_assessment_delivery_track"),
        Index("ix_assessment_delivery_pending", "state", "checked_at"),
    )


class CurrentStudyAssessment(Base):
    __tablename__ = "current_study_assessments"
    track_id: Mapped[UUID] = mapped_column(ForeignKey("vehicle_tracks.id", ondelete="RESTRICT"), primary_key=True)
    event_id: Mapped[UUID] = mapped_column(ForeignKey("study_assessments.event_id", ondelete="RESTRICT"), nullable=False, unique=True)
    assessment_revision: Mapped[int] = mapped_column(BigInteger, nullable=False)


class AssessmentQuarantine(Base):
    __tablename__ = "assessment_quarantine"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    event_id: Mapped[UUID | None] = mapped_column(Uuid)
    payload_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    __table_args__ = (UniqueConstraint("payload_sha256", "reason", name="uq_assessment_quarantine_payload_reason"),)


# The migration contains its own frozen copy. Metadata-created isolated test
# schemas enforce exactly the same history and attachment invariants.
ASSESSMENT_TRIGGER_SQL = [
    """CREATE FUNCTION assessment_reject_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN RAISE EXCEPTION 'immutable assessment history/context'; END; $$""",
    *[f"CREATE TRIGGER immutable_{table} BEFORE UPDATE OR DELETE ON {table} "
      "FOR EACH ROW EXECUTE FUNCTION assessment_reject_mutation()"
      for table in ("assessment_contexts", "study_taxonomies", "study_classes", "study_assessments")],
    """CREATE FUNCTION assessment_check_event_context() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF NOT EXISTS (SELECT 1 FROM assessment_contexts c
        WHERE c.camera_id=NEW.camera_id AND c.session_id=NEW.session_id
          AND NEW.payload->>'camera_id'=NEW.camera_id::text
          AND NEW.payload->>'session_id'=NEW.session_id::text
          AND NEW.payload->>'event_id'=NEW.event_id::text
          AND NEW.payload->>'source_track_id'=NEW.source_track_id::text
          AND NEW.payload->>'source_frame_id'=NEW.source_frame_id::text
          AND NEW.payload->>'assessment_revision'=NEW.assessment_revision::text
          AND NEW.payload->>'assessment_status'=NEW.assessment_status
          AND (NEW.payload->>'study_class') IS NOT DISTINCT FROM NEW.study_class
          AND NEW.payload->>'observed_label'=NEW.observed_label
          AND NEW.payload->>'bundle_id'=c.bundle_id::text
          AND NEW.payload->>'classifier_model_version'=c.classifier_model_version
          AND NEW.payload->>'taxonomy_version'=c.taxonomy_version
          AND NEW.payload->'provenance'=c.provenance
      ) THEN RAISE EXCEPTION 'assessment event/context metadata mismatch'; END IF;
      RETURN NEW;
    END; $$""",
    "CREATE TRIGGER coherent_study_assessments BEFORE INSERT ON study_assessments FOR EACH ROW EXECUTE FUNCTION assessment_check_event_context()",
    """CREATE FUNCTION assessment_check_attachment() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF NEW.track_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM study_assessments a JOIN vehicle_tracks t
          ON t.camera_id=a.camera_id AND t.session_id=a.session_id AND t.source_track_id=a.source_track_id
        JOIN assessment_contexts c ON c.camera_id=a.camera_id AND c.session_id=a.session_id
        WHERE a.event_id=NEW.event_id AND t.id=NEW.track_id AND t.model_version_id=c.detector_model_version_id
      ) THEN RAISE EXCEPTION 'assessment attachment identity mismatch'; END IF;
      IF TG_TABLE_NAME='current_study_assessments' THEN
        IF NOT EXISTS (SELECT 1 FROM study_assessments a WHERE a.event_id=NEW.event_id
          AND a.assessment_revision=NEW.assessment_revision) THEN
          RAISE EXCEPTION 'assessment projection revision mismatch'; END IF;
        IF TG_OP='UPDATE' AND NEW.assessment_revision <= OLD.assessment_revision THEN
          RAISE EXCEPTION 'assessment projection revision must increase'; END IF;
      END IF;
      RETURN NEW;
    END; $$""",
    *[f"CREATE TRIGGER coherent_{table} BEFORE INSERT OR UPDATE ON {table} "
      "FOR EACH ROW EXECUTE FUNCTION assessment_check_attachment()"
      for table in ("assessment_deliveries", "current_study_assessments")],
]
for _statement in ASSESSMENT_TRIGGER_SQL:
    event.listen(Base.metadata, "after_create", DDL(_statement).execute_if(dialect="postgresql"))


PASSAGE_TRIGGER_SQL = [
    """CREATE OR REPLACE FUNCTION passage_reject_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN RAISE EXCEPTION 'immutable passage history/context'; END; $$""",
    """CREATE OR REPLACE FUNCTION passage_check_line_update() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_OP='DELETE' THEN RAISE EXCEPTION 'immutable counting line revision'; END IF;
      IF (to_jsonb(NEW)-'enabled') IS DISTINCT FROM (to_jsonb(OLD)-'enabled') THEN
        RAISE EXCEPTION 'immutable counting line revision';
      END IF;
      RETURN NEW;
    END; $$""",
    "CREATE TRIGGER immutable_counting_line BEFORE UPDATE OR DELETE ON counting_lines "
    "FOR EACH ROW EXECUTE FUNCTION passage_check_line_update()",
    *[f"CREATE TRIGGER immutable_{table} BEFORE UPDATE OR DELETE ON {table} "
      "FOR EACH ROW EXECUTE FUNCTION passage_reject_mutation()"
      for table in ("passage_sessions", "passage_events")],
]
for _statement in PASSAGE_TRIGGER_SQL:
    event.listen(Base.metadata, "after_create", DDL(_statement).execute_if(dialect="postgresql"))


class TurningConfiguration(TimestampMixin, Base):
    __tablename__ = "turning_configurations"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    camera_id: Mapped[UUID] = mapped_column(ForeignKey("cameras.id", ondelete="RESTRICT"), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    config: Mapped[dict] = mapped_column(JSONB, nullable=False)
    config_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    __table_args__ = (
        UniqueConstraint("camera_id", "name", "version", name="uq_turning_configuration_version"),
        Index("uq_turning_configuration_enabled_camera", "camera_id", unique=True, postgresql_where=enabled.is_(True)),
        CheckConstraint("version > 0 AND length(trim(name)) > 0", name="ck_turning_configuration_identity"),
        CheckConstraint("config_sha256 ~ '^[0-9a-f]{64}$'", name="ck_turning_configuration_hash"),
    )


class TurningSession(Base):
    __tablename__ = "turning_sessions"
    session_id: Mapped[UUID] = mapped_column(ForeignKey("analysis_sessions.id", ondelete="RESTRICT"), primary_key=True)
    camera_id: Mapped[UUID] = mapped_column(ForeignKey("cameras.id", ondelete="RESTRICT"), nullable=False)
    configuration_id: Mapped[UUID] = mapped_column(ForeignKey("turning_configurations.id", ondelete="RESTRICT"), nullable=False)
    config: Mapped[dict] = mapped_column(JSONB, nullable=False)
    config_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    timezone_name: Mapped[str] = mapped_column(String(64), nullable=False)


class TurningTrackState(Base):
    __tablename__ = "turning_track_states"
    session_id: Mapped[UUID] = mapped_column(ForeignKey("turning_sessions.session_id", ondelete="RESTRICT"), primary_key=True)
    configuration_id: Mapped[UUID] = mapped_column(ForeignKey("turning_configurations.id", ondelete="RESTRICT"), primary_key=True)
    source_track_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    track_id: Mapped[UUID | None] = mapped_column(ForeignKey("vehicle_tracks.id", ondelete="RESTRICT"))
    state: Mapped[dict] = mapped_column(JSONB, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    __table_args__ = (CheckConstraint("source_track_id > 0", name="ck_turning_state_source_positive"),)


class TurningEvent(Base):
    __tablename__ = "turning_events"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    camera_id: Mapped[UUID] = mapped_column(ForeignKey("cameras.id", ondelete="RESTRICT"), nullable=False)
    session_id: Mapped[UUID] = mapped_column(ForeignKey("turning_sessions.session_id", ondelete="RESTRICT"), nullable=False)
    configuration_id: Mapped[UUID] = mapped_column(ForeignKey("turning_configurations.id", ondelete="RESTRICT"), nullable=False)
    track_id: Mapped[UUID] = mapped_column(ForeignKey("vehicle_tracks.id", ondelete="RESTRICT"), nullable=False)
    source_track_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    occurrence_index: Mapped[int] = mapped_column(Integer, nullable=False)
    from_approach: Mapped[str] = mapped_column(String(5), nullable=False)
    to_approach: Mapped[str] = mapped_column(String(5), nullable=False)
    turn: Mapped[str] = mapped_column(String(7), nullable=False)
    observed_label: Mapped[str] = mapped_column(String(24), nullable=False)
    entered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    exited_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    entry_frame_before: Mapped[int] = mapped_column(BigInteger, nullable=False)
    entry_frame_after: Mapped[int] = mapped_column(BigInteger, nullable=False)
    exit_frame_before: Mapped[int] = mapped_column(BigInteger, nullable=False)
    exit_frame_after: Mapped[int] = mapped_column(BigInteger, nullable=False)
    config_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    __table_args__ = (
        UniqueConstraint("session_id", "configuration_id", "source_track_id", "occurrence_index", name="uq_turning_occurrence"),
        Index("ix_turning_configuration_entered", "configuration_id", "entered_at"),
        CheckConstraint("source_track_id > 0 AND occurrence_index > 0", name="ck_turning_event_identity"),
        CheckConstraint("entered_at < exited_at", name="ck_turning_event_time"),
        CheckConstraint("entry_frame_before >= 0 AND entry_frame_after > entry_frame_before AND exit_frame_before >= entry_frame_before AND exit_frame_after > exit_frame_before AND exit_frame_after >= entry_frame_after", name="ck_turning_event_frames"),
        CheckConstraint("from_approach <> to_approach AND from_approach IN ('north','east','south','west') AND to_approach IN ('north','east','south','west')", name="ck_turning_event_approaches"),
        CheckConstraint("turn IN ('left','through','right')", name="ck_turning_event_turn"),
        CheckConstraint("observed_label IN ('car','motorcycle','bus','truck')", name="ck_turning_event_label"),
    )


class TurningCoverageBucket(Base):
    __tablename__ = "turning_coverage_buckets"
    session_id: Mapped[UUID] = mapped_column(ForeignKey("turning_sessions.session_id", ondelete="RESTRICT"), primary_key=True)
    configuration_id: Mapped[UUID] = mapped_column(ForeignKey("turning_configurations.id", ondelete="RESTRICT"), primary_key=True)
    bucket_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    camera_id: Mapped[UUID] = mapped_column(ForeignKey("cameras.id", ondelete="RESTRICT"), nullable=False)
    analysed_frames: Mapped[int] = mapped_column(BigInteger, nullable=False)
    __table_args__ = (
        Index("ix_turning_coverage_configuration_bucket", "configuration_id", "bucket_start"),
        CheckConstraint("analysed_frames > 0", name="ck_turning_coverage_frames_positive"),
    )


TURNING_TRIGGER_SQL = [
    """CREATE OR REPLACE FUNCTION turning_reject_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN RAISE EXCEPTION 'immutable turning history/context'; END; $$""",
    """CREATE OR REPLACE FUNCTION turning_check_configuration_update() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_OP='DELETE' THEN RAISE EXCEPTION 'immutable turning configuration'; END IF;
      IF (to_jsonb(NEW)-'enabled'-'updated_at') IS DISTINCT FROM (to_jsonb(OLD)-'enabled'-'updated_at') THEN
        RAISE EXCEPTION 'immutable turning configuration'; END IF;
      RETURN NEW;
    END; $$""",
    "CREATE TRIGGER immutable_turning_configuration BEFORE UPDATE OR DELETE ON turning_configurations FOR EACH ROW EXECUTE FUNCTION turning_check_configuration_update()",
    *[f"CREATE TRIGGER immutable_{table} BEFORE UPDATE OR DELETE ON {table} FOR EACH ROW EXECUTE FUNCTION turning_reject_mutation()"
      for table in ("turning_sessions", "turning_events")],
    """CREATE OR REPLACE FUNCTION turning_check_session() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF NOT EXISTS (SELECT 1 FROM analysis_sessions a JOIN turning_configurations c ON c.camera_id=a.camera_id
        WHERE a.id=NEW.session_id AND a.camera_id=NEW.camera_id AND c.id=NEW.configuration_id
        AND c.config=NEW.config AND c.config_sha256=NEW.config_sha256 AND c.config->>'timezone_name'=NEW.timezone_name FOR SHARE)
      THEN RAISE EXCEPTION 'turning session configuration mismatch'; END IF;
      RETURN NEW;
    END; $$""",
    "CREATE TRIGGER coherent_turning_session BEFORE INSERT ON turning_sessions FOR EACH ROW EXECUTE FUNCTION turning_check_session()",
    """CREATE OR REPLACE FUNCTION turning_check_child() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE pinned turning_sessions%ROWTYPE;
    BEGIN
      SELECT * INTO pinned FROM turning_sessions WHERE session_id=NEW.session_id FOR SHARE;
      IF NOT FOUND OR pinned.configuration_id<>NEW.configuration_id THEN
        RAISE EXCEPTION 'turning child configuration mismatch'; END IF;
      IF TG_TABLE_NAME='turning_track_states' THEN
        IF NEW.track_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM vehicle_tracks t WHERE t.id=NEW.track_id
          AND t.camera_id=pinned.camera_id AND t.session_id=NEW.session_id AND t.source_track_id=NEW.source_track_id FOR SHARE)
        THEN RAISE EXCEPTION 'turning state track mismatch'; END IF;
      ELSE
        IF NEW.camera_id<>pinned.camera_id THEN RAISE EXCEPTION 'turning child camera mismatch'; END IF;
        IF TG_TABLE_NAME='turning_events' THEN
          IF NEW.config_sha256<>pinned.config_sha256 OR NOT EXISTS (SELECT 1 FROM vehicle_tracks t
            WHERE t.id=NEW.track_id AND t.camera_id=NEW.camera_id AND t.session_id=NEW.session_id AND t.source_track_id=NEW.source_track_id FOR SHARE)
          OR NOT EXISTS (SELECT 1 FROM jsonb_array_elements(pinned.config->'routes') r
            WHERE r->>'from_approach'=NEW.from_approach AND r->>'to_approach'=NEW.to_approach AND r->>'turn'=NEW.turn)
          THEN RAISE EXCEPTION 'turning event identity or route mismatch'; END IF;
        ELSE
          IF mod(extract(epoch FROM (NEW.bucket_start - date_trunc('day', NEW.bucket_start AT TIME ZONE pinned.timezone_name) AT TIME ZONE pinned.timezone_name))::numeric,900)<>0
          THEN RAISE EXCEPTION 'turning coverage bucket alignment mismatch'; END IF;
        END IF;
      END IF;
      RETURN NEW;
    END; $$""",
    *[f"CREATE TRIGGER coherent_{table} BEFORE INSERT OR UPDATE ON {table} FOR EACH ROW EXECUTE FUNCTION turning_check_child()"
      for table in ("turning_track_states", "turning_events", "turning_coverage_buckets")],
    """CREATE OR REPLACE FUNCTION turning_protect_parent_identity() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_TABLE_NAME='analysis_sessions' THEN
        IF NEW.camera_id IS DISTINCT FROM OLD.camera_id AND EXISTS (SELECT 1 FROM turning_sessions WHERE session_id=OLD.id)
        THEN RAISE EXCEPTION 'pinned turning session identity'; END IF;
      ELSE
        IF (NEW.camera_id,NEW.session_id,NEW.source_track_id) IS DISTINCT FROM (OLD.camera_id,OLD.session_id,OLD.source_track_id)
          AND (EXISTS (SELECT 1 FROM turning_events WHERE track_id=OLD.id) OR EXISTS (SELECT 1 FROM turning_track_states WHERE track_id=OLD.id))
        THEN RAISE EXCEPTION 'pinned turning track identity'; END IF;
      END IF;
      RETURN NEW;
    END; $$""",
    "CREATE TRIGGER coherent_turning_analysis_identity BEFORE UPDATE ON analysis_sessions FOR EACH ROW EXECUTE FUNCTION turning_protect_parent_identity()",
    "CREATE TRIGGER coherent_turning_track_identity BEFORE UPDATE ON vehicle_tracks FOR EACH ROW EXECUTE FUNCTION turning_protect_parent_identity()",
]
for _statement in TURNING_TRIGGER_SQL:
    event.listen(Base.metadata, "after_create", DDL(_statement.replace("%", "%%")).execute_if(dialect="postgresql"))

SPEED_TRIGGER_SQL = [
    """CREATE OR REPLACE FUNCTION speed_reject_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN RAISE EXCEPTION 'speed measurement history is immutable'; END; $$""",
    "CREATE TRIGGER immutable_speed_measurements BEFORE UPDATE OR DELETE ON speed_measurements FOR EACH ROW EXECUTE FUNCTION speed_reject_mutation()",
]
for _statement in SPEED_TRIGGER_SQL:
    event.listen(Base.metadata, 'after_create', DDL(_statement).execute_if(dialect='postgresql'))


class OperatorReview(Base):
    """Immutable attributed prototype assignment; never model/field approval."""
    __tablename__ = 'operator_reviews'
    operation_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    track_id: Mapped[UUID] = mapped_column(ForeignKey('vehicle_tracks.id', ondelete='RESTRICT'), nullable=False)
    review_revision: Mapped[int] = mapped_column(BigInteger, nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    canonical_request_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    target_identity: Mapped[dict] = mapped_column(JSONB, nullable=False)
    target_identity_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    study_class: Mapped[str | None] = mapped_column(String(2), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    actor: Mapped[str] = mapped_column(String(120), nullable=False)
    entry_origin: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[str] = mapped_column(String(1024), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    observed_label: Mapped[str | None] = mapped_column(String(24), nullable=True)
    test_only: Mapped[bool] = mapped_column(Boolean, nullable=False)
    field_accepted: Mapped[bool] = mapped_column(Boolean, nullable=False)
    __table_args__ = (
        UniqueConstraint('track_id', 'review_revision', name='uq_operator_review_track_revision'),
        CheckConstraint('review_revision > 0 AND schema_version = 1', name='ck_operator_review_version'),
        CheckConstraint("(status = 'assigned' AND study_class IS NOT NULL AND study_class IN ('LV','MV','HV','MC')) OR (status = 'unresolved' AND study_class IS NULL)", name='ck_operator_review_class'),
        CheckConstraint("length(btrim(actor)) BETWEEN 1 AND 120 AND actor !~ '[[:cntrl:]]' AND length(btrim(reason)) BETWEEN 1 AND 1024", name='ck_operator_review_text'),
        CheckConstraint("entry_origin IN ('operator_entry','automated_walkthrough','synthetic_fixture') AND (entry_origin <> 'automated_walkthrough' OR actor = 'Automated prototype walkthrough')", name='ck_operator_review_origin'),
        CheckConstraint('test_only IS TRUE AND field_accepted IS FALSE', name='ck_operator_review_flags'),
        CheckConstraint("canonical_request_sha256 ~ '^[0-9a-f]{64}$' AND target_identity_sha256 ~ '^[0-9a-f]{64}$'", name='ck_operator_review_hashes'),
        CheckConstraint("COALESCE(jsonb_typeof(target_identity) = 'object' AND target_identity ?& ARRAY['track_id','camera_id','session_id','source_track_id','detector_model_id'], FALSE)", name='ck_operator_review_identity'),
    )


OPERATOR_REVIEW_TRIGGER_SQL = [
    """CREATE OR REPLACE FUNCTION operator_review_reject_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN RAISE EXCEPTION 'operator review history is immutable'; END; $$""",
    "CREATE TRIGGER immutable_operator_reviews BEFORE UPDATE OR DELETE ON operator_reviews FOR EACH ROW EXECUTE FUNCTION operator_review_reject_mutation()",
    """CREATE OR REPLACE FUNCTION operator_review_check_target() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE target vehicle_tracks%ROWTYPE;
    BEGIN
      SELECT * INTO target FROM vehicle_tracks WHERE id=NEW.track_id FOR SHARE;
      IF NOT FOUND OR NEW.target_identity IS DISTINCT FROM jsonb_build_object(
        'track_id',target.id::text,'camera_id',target.camera_id::text,
        'session_id',target.session_id::text,'source_track_id',target.source_track_id,
        'detector_model_id',target.model_version_id::text)
        OR NEW.observed_label IS DISTINCT FROM target.observed_label THEN
        RAISE EXCEPTION 'operator review target identity mismatch';
      END IF;
      RETURN NEW;
    END; $$""",
    "CREATE TRIGGER coherent_operator_review_target BEFORE INSERT ON operator_reviews FOR EACH ROW EXECUTE FUNCTION operator_review_check_target()",
]
for _statement in OPERATOR_REVIEW_TRIGGER_SQL:
    event.listen(OperatorReview.__table__, 'after_create', DDL(_statement.replace('%', '%%')).execute_if(dialect='postgresql'))
