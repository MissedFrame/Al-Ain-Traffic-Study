"""Add immutable observation timing without rewriting existing speed history.

Revision ID: 0a9c72de4b61
Revises: f810ab3d9624
Original deployment rollout is a separately authorized operation.
"""
from alembic import op

revision = '0a9c72de4b61'
down_revision = 'f810ab3d9624'
branch_labels = None
depends_on = None


def upgrade():
    op.execute('ALTER TABLE speed_measurements ADD COLUMN observed_at TIMESTAMPTZ NULL, '
               'ADD COLUMN observation_timing JSONB NULL, '
               'ADD COLUMN observation_timing_sha256 VARCHAR(64) NULL')
    op.execute("""ALTER TABLE speed_measurements ADD CONSTRAINT ck_speed_observation_timing CHECK (
        (observed_at IS NULL AND observation_timing IS NULL AND observation_timing_sha256 IS NULL)
        OR (observed_at IS NOT NULL AND observation_timing IS NOT NULL AND observation_timing_sha256 IS NOT NULL
            AND COALESCE(jsonb_typeof(observation_timing) = 'object'
                AND observation_timing->'schema_version' = '1'::jsonb
                AND observation_timing ?& ARRAY['schema_version','measurement_id','payload_sha256','camera_id',
                    'session_id','source_epoch','observation_anchor','anchor_sha256','selected_instant',
                    'selected_source_seconds_rational','observed_at','precision']
                AND jsonb_typeof(observation_timing->'observation_anchor') = 'object'
                AND (observation_timing->'observation_anchor') ?& ARRAY['schema_version','epoch','anchor_pts',
                    'time_base_num','time_base_den','anchor_utc','origin_kind','mapping_method']
                AND observation_timing_sha256 ~ '^[0-9a-f]{64}$'
                AND observation_timing->>'anchor_sha256' ~ '^[0-9a-f]{64}$', FALSE)))""")
    op.execute('CREATE INDEX ix_speed_camera_observed ON speed_measurements(camera_id,observed_at,id) WHERE observed_at IS NOT NULL')
    op.execute('CREATE INDEX ix_speed_camera_unknown_created ON speed_measurements(camera_id,created_at,id) WHERE observed_at IS NULL')


def downgrade():
    raise RuntimeError('Observation timing is immutable history; use a reviewed archival migration')
