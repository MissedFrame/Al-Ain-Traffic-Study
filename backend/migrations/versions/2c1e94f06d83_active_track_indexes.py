"""Use stable track keys for open-track lookups and session history.

Run during the normal stopped-writer upgrade. Both supported installers
provide a transaction, so a failed build or lock timeout leaves the original
indexes and Alembic revision intact. No track rows are changed.
"""
from alembic import op
import sqlalchemy as sa


revision = '2c1e94f06d83'
down_revision = '1b0d83ef5c72'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_index('ix_track_session', 'vehicle_tracks', ['session_id'])
    op.create_index('ix_track_open_session_source', 'vehicle_tracks',
                    ['session_id', 'source_track_id'], postgresql_where=sa.text('ended_at IS NULL'))
    op.drop_index('ix_track_session_last_seen', table_name='vehicle_tracks')


def downgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_index('ix_track_session_last_seen', 'vehicle_tracks', ['session_id', 'last_seen_at'])
    op.drop_index('ix_track_open_session_source', table_name='vehicle_tracks')
    op.drop_index('ix_track_session', table_name='vehicle_tracks')
