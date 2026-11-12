"""Add prospective passage counting without changing historical traffic rows.

Revision ID: c6d8e012b741
Revises: b5c9d021a630
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = 'c6d8e012b741'
down_revision = 'b5c9d021a630'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('counting_lines',
        sa.Column('id', sa.Uuid(), primary_key=True),
        sa.Column('camera_id', sa.Uuid(), sa.ForeignKey('cameras.id', ondelete='RESTRICT'), nullable=False),
        sa.Column('name', sa.String(120), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('enabled', sa.Boolean(), nullable=False),
        sa.Column('config', postgresql.JSONB(), nullable=False),
        sa.Column('config_sha256', sa.String(64), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint('camera_id', 'name', 'version', name='uq_counting_line_version'),
        sa.CheckConstraint('version > 0', name='ck_counting_line_version_positive'))
    op.create_index('uq_counting_line_enabled_name', 'counting_lines', ['camera_id', 'name'],
                    unique=True, postgresql_where=sa.text('enabled IS TRUE'))
    op.create_table('passage_sessions',
        sa.Column('session_id', sa.Uuid(), sa.ForeignKey('analysis_sessions.id', ondelete='RESTRICT'), primary_key=True),
        sa.Column('context', postgresql.JSONB(), nullable=False),
        sa.Column('context_sha256', sa.String(64), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False))
    op.create_table('passage_track_states',
        sa.Column('session_id', sa.Uuid(), sa.ForeignKey('analysis_sessions.id', ondelete='RESTRICT'), primary_key=True),
        sa.Column('line_id', sa.Uuid(), sa.ForeignKey('counting_lines.id', ondelete='RESTRICT'), primary_key=True),
        sa.Column('source_track_id', sa.BigInteger(), primary_key=True),
        sa.Column('state', postgresql.JSONB(), nullable=False),
        sa.Column('last_seen_at', sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint('source_track_id > 0', name='ck_passage_state_source_positive'))
    op.create_table('passage_events',
        sa.Column('id', sa.Uuid(), primary_key=True),
        sa.Column('camera_id', sa.Uuid(), sa.ForeignKey('cameras.id', ondelete='RESTRICT'), nullable=False),
        sa.Column('session_id', sa.Uuid(), sa.ForeignKey('analysis_sessions.id', ondelete='RESTRICT'), nullable=False),
        sa.Column('line_id', sa.Uuid(), sa.ForeignKey('counting_lines.id', ondelete='RESTRICT'), nullable=False),
        sa.Column('track_id', sa.Uuid(), sa.ForeignKey('vehicle_tracks.id', ondelete='RESTRICT'), nullable=False),
        sa.Column('source_track_id', sa.BigInteger(), nullable=False),
        sa.Column('crossing_index', sa.Integer(), nullable=False),
        sa.Column('direction', sa.String(32), nullable=False),
        sa.Column('crossed_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('frame_before', sa.BigInteger(), nullable=False),
        sa.Column('frame_after', sa.BigInteger(), nullable=False),
        sa.Column('observed_label', sa.String(24), nullable=False),
        sa.Column('context_sha256', sa.String(64), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint('session_id', 'line_id', 'source_track_id', 'crossing_index', name='uq_passage_crossing'),
        sa.CheckConstraint('source_track_id > 0 AND crossing_index > 0', name='ck_passage_identity_positive'),
        sa.CheckConstraint('frame_before >= 0 AND frame_after > frame_before', name='ck_passage_frame_order'),
        sa.CheckConstraint("direction IN ('negative_to_positive','positive_to_negative')", name='ck_passage_direction'),
        sa.CheckConstraint("observed_label IN ('car','motorcycle','bus','truck')", name='ck_passage_label'))
    op.create_index('ix_passage_line_crossed', 'passage_events', ['line_id', 'crossed_at'])
    op.create_table('passage_coverage_buckets',
        sa.Column('session_id', sa.Uuid(), sa.ForeignKey('analysis_sessions.id', ondelete='RESTRICT'), primary_key=True),
        sa.Column('line_id', sa.Uuid(), sa.ForeignKey('counting_lines.id', ondelete='RESTRICT'), primary_key=True),
        sa.Column('bucket_start', sa.DateTime(timezone=True), primary_key=True),
        sa.Column('frame_count', sa.BigInteger(), nullable=False),
        sa.Column('first_frame_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('last_frame_at', sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint('frame_count > 0', name='ck_passage_coverage_frames_positive'),
        sa.CheckConstraint('last_frame_at >= first_frame_at', name='ck_passage_coverage_time_order'))
    op.create_index('ix_passage_coverage_line_bucket', 'passage_coverage_buckets', ['line_id', 'bucket_start'])
    # Frozen copies: keep metadata-created isolated schemas equivalent.
    op.execute("""CREATE OR REPLACE FUNCTION passage_reject_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN RAISE EXCEPTION 'immutable passage history/context'; END; $$""")
    op.execute("""CREATE OR REPLACE FUNCTION passage_check_line_update() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_OP='DELETE' THEN RAISE EXCEPTION 'immutable counting line revision'; END IF;
      IF (to_jsonb(NEW)-'enabled') IS DISTINCT FROM (to_jsonb(OLD)-'enabled') THEN
        RAISE EXCEPTION 'immutable counting line revision';
      END IF;
      RETURN NEW;
    END; $$""")
    op.execute('CREATE TRIGGER immutable_counting_line BEFORE UPDATE OR DELETE ON counting_lines '
               'FOR EACH ROW EXECUTE FUNCTION passage_check_line_update()')
    for table in ('passage_sessions', 'passage_events'):
        op.execute(f'CREATE TRIGGER immutable_{table} BEFORE UPDATE OR DELETE ON {table} '
                   'FOR EACH ROW EXECUTE FUNCTION passage_reject_mutation()')


def downgrade():
    # Explicit destructive rollback is for disposable schemas, never rollout.
    for table in ('passage_coverage_buckets', 'passage_events', 'passage_track_states', 'passage_sessions', 'counting_lines'):
        op.drop_table(table)
    op.execute('DROP FUNCTION passage_check_line_update()')
    op.execute('DROP FUNCTION passage_reject_mutation()')
