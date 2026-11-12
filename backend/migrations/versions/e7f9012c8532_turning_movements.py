"""Independent prospective turning movements and coherent pinned history.

Revision ID: e7f9012c8532
Revises: c6d8e012b741
"""
from alembic import op

revision = 'e7f9012c8532'
down_revision = 'c6d8e012b741'
branch_labels = None
depends_on = None

# Frozen schema SQL; this migration deliberately never imports live ORM metadata.
UPGRADE_SQL = [
    """CREATE TABLE turning_configurations (
	id UUID NOT NULL, 
	camera_id UUID NOT NULL, 
	name VARCHAR(120) NOT NULL, 
	version INTEGER NOT NULL, 
	enabled BOOLEAN NOT NULL, 
	config JSONB NOT NULL, 
	config_sha256 VARCHAR(64) NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_turning_configuration_version UNIQUE (camera_id, name, version), 
	CONSTRAINT ck_turning_configuration_identity CHECK (version > 0 AND length(trim(name)) > 0), 
	CONSTRAINT ck_turning_configuration_hash CHECK (config_sha256 ~ '^[0-9a-f]{64}$'), 
	FOREIGN KEY(camera_id) REFERENCES cameras (id) ON DELETE RESTRICT
)""",
    """CREATE UNIQUE INDEX uq_turning_configuration_enabled_camera ON turning_configurations (camera_id) WHERE enabled IS true""",
    """CREATE TABLE turning_sessions (
	session_id UUID NOT NULL, 
	camera_id UUID NOT NULL, 
	configuration_id UUID NOT NULL, 
	config JSONB NOT NULL, 
	config_sha256 VARCHAR(64) NOT NULL, 
	timezone_name VARCHAR(64) NOT NULL, 
	PRIMARY KEY (session_id), 
	FOREIGN KEY(session_id) REFERENCES analysis_sessions (id) ON DELETE RESTRICT, 
	FOREIGN KEY(camera_id) REFERENCES cameras (id) ON DELETE RESTRICT, 
	FOREIGN KEY(configuration_id) REFERENCES turning_configurations (id) ON DELETE RESTRICT
)""",
    """CREATE TABLE turning_track_states (
	session_id UUID NOT NULL, 
	configuration_id UUID NOT NULL, 
	source_track_id BIGINT NOT NULL, 
	track_id UUID, 
	state JSONB NOT NULL, 
	last_seen_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (session_id, configuration_id, source_track_id), 
	CONSTRAINT ck_turning_state_source_positive CHECK (source_track_id > 0), 
	FOREIGN KEY(session_id) REFERENCES turning_sessions (session_id) ON DELETE RESTRICT, 
	FOREIGN KEY(configuration_id) REFERENCES turning_configurations (id) ON DELETE RESTRICT, 
	FOREIGN KEY(track_id) REFERENCES vehicle_tracks (id) ON DELETE RESTRICT
)""",
    """CREATE TABLE turning_events (
	id UUID NOT NULL, 
	camera_id UUID NOT NULL, 
	session_id UUID NOT NULL, 
	configuration_id UUID NOT NULL, 
	track_id UUID NOT NULL, 
	source_track_id BIGINT NOT NULL, 
	occurrence_index INTEGER NOT NULL, 
	from_approach VARCHAR(5) NOT NULL, 
	to_approach VARCHAR(5) NOT NULL, 
	turn VARCHAR(7) NOT NULL, 
	observed_label VARCHAR(24) NOT NULL, 
	entered_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	exited_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	entry_frame_before BIGINT NOT NULL, 
	entry_frame_after BIGINT NOT NULL, 
	exit_frame_before BIGINT NOT NULL, 
	exit_frame_after BIGINT NOT NULL, 
	config_sha256 VARCHAR(64) NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_turning_occurrence UNIQUE (session_id, configuration_id, source_track_id, occurrence_index), 
	CONSTRAINT ck_turning_event_identity CHECK (source_track_id > 0 AND occurrence_index > 0), 
	CONSTRAINT ck_turning_event_time CHECK (entered_at < exited_at), 
	CONSTRAINT ck_turning_event_frames CHECK (entry_frame_before >= 0 AND entry_frame_after > entry_frame_before AND exit_frame_before >= entry_frame_before AND exit_frame_after > exit_frame_before AND exit_frame_after >= entry_frame_after), 
	CONSTRAINT ck_turning_event_approaches CHECK (from_approach <> to_approach AND from_approach IN ('north','east','south','west') AND to_approach IN ('north','east','south','west')), 
	CONSTRAINT ck_turning_event_turn CHECK (turn IN ('left','through','right')), 
	CONSTRAINT ck_turning_event_label CHECK (observed_label IN ('car','motorcycle','bus','truck')), 
	FOREIGN KEY(camera_id) REFERENCES cameras (id) ON DELETE RESTRICT, 
	FOREIGN KEY(session_id) REFERENCES turning_sessions (session_id) ON DELETE RESTRICT, 
	FOREIGN KEY(configuration_id) REFERENCES turning_configurations (id) ON DELETE RESTRICT, 
	FOREIGN KEY(track_id) REFERENCES vehicle_tracks (id) ON DELETE RESTRICT
)""",
    """CREATE INDEX ix_turning_configuration_entered ON turning_events (configuration_id, entered_at)""",
    """CREATE TABLE turning_coverage_buckets (
	session_id UUID NOT NULL, 
	configuration_id UUID NOT NULL, 
	bucket_start TIMESTAMP WITH TIME ZONE NOT NULL, 
	camera_id UUID NOT NULL, 
	analysed_frames BIGINT NOT NULL, 
	PRIMARY KEY (session_id, configuration_id, bucket_start), 
	CONSTRAINT ck_turning_coverage_frames_positive CHECK (analysed_frames > 0), 
	FOREIGN KEY(session_id) REFERENCES turning_sessions (session_id) ON DELETE RESTRICT, 
	FOREIGN KEY(configuration_id) REFERENCES turning_configurations (id) ON DELETE RESTRICT, 
	FOREIGN KEY(camera_id) REFERENCES cameras (id) ON DELETE RESTRICT
)""",
    """CREATE INDEX ix_turning_coverage_configuration_bucket ON turning_coverage_buckets (configuration_id, bucket_start)""",
    """CREATE OR REPLACE FUNCTION turning_reject_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN RAISE EXCEPTION 'immutable turning history/context'; END; $$""",
    """CREATE OR REPLACE FUNCTION turning_check_configuration_update() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_OP='DELETE' THEN RAISE EXCEPTION 'immutable turning configuration'; END IF;
      IF (to_jsonb(NEW)-'enabled'-'updated_at') IS DISTINCT FROM (to_jsonb(OLD)-'enabled'-'updated_at') THEN
        RAISE EXCEPTION 'immutable turning configuration'; END IF;
      RETURN NEW;
    END; $$""",
    """CREATE TRIGGER immutable_turning_configuration BEFORE UPDATE OR DELETE ON turning_configurations FOR EACH ROW EXECUTE FUNCTION turning_check_configuration_update()""",
    """CREATE TRIGGER immutable_turning_sessions BEFORE UPDATE OR DELETE ON turning_sessions FOR EACH ROW EXECUTE FUNCTION turning_reject_mutation()""",
    """CREATE TRIGGER immutable_turning_events BEFORE UPDATE OR DELETE ON turning_events FOR EACH ROW EXECUTE FUNCTION turning_reject_mutation()""",
    """CREATE OR REPLACE FUNCTION turning_check_session() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF NOT EXISTS (SELECT 1 FROM analysis_sessions a JOIN turning_configurations c ON c.camera_id=a.camera_id
        WHERE a.id=NEW.session_id AND a.camera_id=NEW.camera_id AND c.id=NEW.configuration_id
        AND c.config=NEW.config AND c.config_sha256=NEW.config_sha256 AND c.config->>'timezone_name'=NEW.timezone_name FOR SHARE)
      THEN RAISE EXCEPTION 'turning session configuration mismatch'; END IF;
      RETURN NEW;
    END; $$""",
    """CREATE TRIGGER coherent_turning_session BEFORE INSERT ON turning_sessions FOR EACH ROW EXECUTE FUNCTION turning_check_session()""",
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
    """CREATE TRIGGER coherent_turning_track_states BEFORE INSERT OR UPDATE ON turning_track_states FOR EACH ROW EXECUTE FUNCTION turning_check_child()""",
    """CREATE TRIGGER coherent_turning_events BEFORE INSERT OR UPDATE ON turning_events FOR EACH ROW EXECUTE FUNCTION turning_check_child()""",
    """CREATE TRIGGER coherent_turning_coverage_buckets BEFORE INSERT OR UPDATE ON turning_coverage_buckets FOR EACH ROW EXECUTE FUNCTION turning_check_child()""",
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
    """CREATE TRIGGER coherent_turning_analysis_identity BEFORE UPDATE ON analysis_sessions FOR EACH ROW EXECUTE FUNCTION turning_protect_parent_identity()""",
    """CREATE TRIGGER coherent_turning_track_identity BEFORE UPDATE ON vehicle_tracks FOR EACH ROW EXECUTE FUNCTION turning_protect_parent_identity()""",
]


def upgrade():
    for statement in UPGRADE_SQL:
        op.execute(statement)


def downgrade():
    op.execute('DROP TRIGGER coherent_turning_analysis_identity ON analysis_sessions')
    op.execute('DROP TRIGGER coherent_turning_track_identity ON vehicle_tracks')
    for table in ('turning_coverage_buckets','turning_events','turning_track_states','turning_sessions','turning_configurations'):
        op.execute('DROP TABLE ' + table)
    for function in ('turning_protect_parent_identity','turning_check_child','turning_check_session','turning_check_configuration_update','turning_reject_mutation'):
        op.execute('DROP FUNCTION ' + function + '()')
