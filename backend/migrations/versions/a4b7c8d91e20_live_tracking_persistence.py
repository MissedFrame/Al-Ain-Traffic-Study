"""Add analysis session identity and generic traffic labels.

Revision ID: a4b7c8d91e20
Revises: d3d0a0a1a1bc
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "a4b7c8d91e20"
down_revision: Union[str, Sequence[str], None] = "d3d0a0a1a1bc"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("cameras", sa.Column("is_active", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.create_index(
        "uq_camera_active_singleton", "cameras", ["is_active"], unique=True,
        postgresql_where=sa.text("is_active IS TRUE"),
    )

    op.create_table(
        "analysis_sessions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("camera_id", sa.Uuid(), nullable=False),
        sa.Column("model_version_id", sa.Uuid(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_frame_id", sa.BigInteger(), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("end_reason", sa.String(length=48), nullable=True),
        sa.ForeignKeyConstraint(["camera_id"], ["cameras.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["model_version_id"], ["model_versions.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_session_camera_started", "analysis_sessions", ["camera_id", "started_at"])

    op.add_column("vehicle_tracks", sa.Column("session_id", sa.Uuid(), nullable=True))
    op.add_column("vehicle_tracks", sa.Column("source_track_id", sa.BigInteger(), nullable=True))
    op.add_column("vehicle_tracks", sa.Column("observed_label", sa.String(length=24), nullable=True))
    op.add_column("vehicle_tracks", sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("vehicle_tracks", sa.Column("observation_count", sa.BigInteger(), server_default="1", nullable=False))
    op.add_column("vehicle_tracks", sa.Column("missed_frame_count", sa.Integer(), server_default="0", nullable=False))
    op.add_column("vehicle_tracks", sa.Column("first_frame_id", sa.BigInteger(), nullable=True))
    op.add_column("vehicle_tracks", sa.Column("last_frame_id", sa.BigInteger(), nullable=True))
    op.add_column("vehicle_tracks", sa.Column("last_box", postgresql.JSONB(astext_type=sa.Text()), nullable=True))
    op.add_column("vehicle_tracks", sa.Column("end_reason", sa.String(length=48), nullable=True))
    op.create_foreign_key(
        "fk_vehicle_tracks_session_id_analysis_sessions", "vehicle_tracks", "analysis_sessions",
        ["session_id"], ["id"], ondelete="RESTRICT",
    )
    op.create_unique_constraint(
        "uq_track_session_source_id", "vehicle_tracks", ["camera_id", "session_id", "source_track_id"]
    )
    op.create_check_constraint(
        "ck_track_observed_label",
        "vehicle_tracks",
        "observed_label IS NULL OR observed_label IN ('person','bicycle','car','motorcycle','bus','truck')",
    )
    op.create_check_constraint("ck_track_observation_count_positive", "vehicle_tracks", "observation_count > 0")
    op.create_index("ix_track_session_last_seen", "vehicle_tracks", ["session_id", "last_seen_at"])

    bind = op.get_bind()
    classes = sa.table(
        "vehicle_classes", sa.column("code", sa.String()), sa.column("label", sa.String())
    )
    for code, label in (
        ("PERSON", "Person"),
        ("BICYCLE", "Bicycle"),
        ("CAR", "Car"),
        ("BUS", "Bus"),
        ("TRUCK", "Truck"),
    ):
        bind.execute(
            sa.text("INSERT INTO vehicle_classes (code,label) VALUES (:code,:label) ON CONFLICT (code) DO NOTHING"),
            {"code": code, "label": label},
        )


def downgrade() -> None:
    op.drop_index("ix_track_session_last_seen", table_name="vehicle_tracks")
    op.drop_constraint("ck_track_observation_count_positive", "vehicle_tracks", type_="check")
    op.drop_constraint("ck_track_observed_label", "vehicle_tracks", type_="check")
    op.drop_constraint("uq_track_session_source_id", "vehicle_tracks", type_="unique")
    op.drop_constraint("fk_vehicle_tracks_session_id_analysis_sessions", "vehicle_tracks", type_="foreignkey")
    for column in (
        "end_reason", "last_box", "last_frame_id", "first_frame_id", "missed_frame_count", "observation_count",
        "last_seen_at", "observed_label", "source_track_id", "session_id",
    ):
        op.drop_column("vehicle_tracks", column)
    op.drop_index("ix_session_camera_started", table_name="analysis_sessions")
    op.drop_table("analysis_sessions")
    op.drop_index("uq_camera_active_singleton", table_name="cameras")
    op.drop_column("cameras", "is_active")
    # Keep the additive generic class seed rows: later data may reference them.
