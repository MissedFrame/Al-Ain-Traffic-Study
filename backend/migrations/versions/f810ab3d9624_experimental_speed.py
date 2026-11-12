"""Immutable experimental section-speed evidence.

Revision ID: f810ab3d9624
Revises: e7f9012c8532
"""
from alembic import op
revision='f810ab3d9624'
down_revision='e7f9012c8532'
branch_labels=None
depends_on=None

def upgrade():
    op.execute("""CREATE TABLE speed_measurements (
        id VARCHAR(64) PRIMARY KEY,
        camera_id UUID NOT NULL REFERENCES cameras(id) ON DELETE RESTRICT,
        session_id UUID NOT NULL REFERENCES analysis_sessions(id) ON DELETE RESTRICT,
        source_track_id BIGINT NOT NULL, source_epoch VARCHAR(256) NOT NULL,
        calibration_id VARCHAR(256) NOT NULL, calculation_sha256 VARCHAR(64) NOT NULL,
        direction VARCHAR(12) NOT NULL, observed_label VARCHAR(24) NOT NULL,
        speed_kmh DOUBLE PRECISION NOT NULL, elapsed_seconds DOUBLE PRECISION NOT NULL,
        payload_sha256 VARCHAR(64) NOT NULL, evidence JSONB NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT ck_speed_direction CHECK(direction IN ('a_to_b','b_to_a')),
        CONSTRAINT ck_speed_vehicle CHECK(observed_label IN ('car','motorcycle','bus','truck')),
        CONSTRAINT ck_speed_positive CHECK(source_track_id > 0 AND speed_kmh > 0 AND elapsed_seconds > 0),
        CONSTRAINT ck_speed_experimental CHECK(evidence->>'field_accepted' = 'false' AND evidence->>'test_only' = 'true'))""")
    op.execute('CREATE INDEX ix_speed_camera_session_calculation ON speed_measurements(camera_id,session_id,calculation_sha256)')
    op.execute("""CREATE OR REPLACE FUNCTION speed_reject_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN RAISE EXCEPTION 'speed measurement history is immutable'; END; $$""")
    op.execute('CREATE TRIGGER immutable_speed_measurements BEFORE UPDATE OR DELETE ON speed_measurements FOR EACH ROW EXECUTE FUNCTION speed_reject_mutation()')

def downgrade():
    raise RuntimeError('Speed history is durable; use an explicitly reviewed archival migration')
