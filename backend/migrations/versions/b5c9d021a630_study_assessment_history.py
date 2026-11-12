"""Add immutable study assessment history and independent durable attachment inbox.

Generic tracks/classes are untouched. Rollback should disable assessment production;
downgrade drops assessment-only history and requires an explicit data-retention decision.
Revision ID: b5c9d021a630
Revises: a4b7c8d91e20
"""
from alembic import op

revision = "b5c9d021a630"
down_revision = "a4b7c8d91e20"
branch_labels = None
depends_on = None

STATEMENTS = ['\n'
 'CREATE TABLE assessment_quarantine (\n'
 '\tid UUID NOT NULL, \n'
 '\tevent_id UUID, \n'
 '\tpayload_sha256 VARCHAR(64) NOT NULL, \n'
 '\treason VARCHAR(128) NOT NULL, \n'
 '\tcreated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n'
 '\tPRIMARY KEY (id), \n'
 '\tCONSTRAINT uq_assessment_quarantine_payload_reason UNIQUE (payload_sha256, reason)\n'
 ')\n'
 '\n',
 '\n'
 'CREATE TABLE study_classes (\n'
 '\tcode VARCHAR(2) NOT NULL, \n'
 '\tPRIMARY KEY (code), \n'
 "\tCONSTRAINT ck_study_class_code CHECK (code IN ('LV','MV','HV','MC'))\n"
 ')\n'
 '\n',
 '\n'
 'CREATE TABLE study_taxonomies (\n'
 '\tversion VARCHAR(128) NOT NULL, \n'
 '\tsha256 VARCHAR(64) NOT NULL, \n'
 '\tcreated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n'
 '\tPRIMARY KEY (version)\n'
 ')\n'
 '\n',
 '\n'
 'CREATE TABLE assessment_contexts (\n'
 '\tcamera_id UUID NOT NULL, \n'
 '\tsession_id UUID NOT NULL, \n'
 '\tdetector_model_version_id UUID NOT NULL, \n'
 '\tbundle_id UUID NOT NULL, \n'
 '\tclassifier_model_version VARCHAR(128) NOT NULL, \n'
 '\ttaxonomy_version VARCHAR(128) NOT NULL, \n'
 '\tprovenance JSONB NOT NULL, \n'
 '\tpayload_sha256 VARCHAR(64) NOT NULL, \n'
 '\tcreated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n'
 '\tPRIMARY KEY (camera_id, session_id), \n'
 '\tFOREIGN KEY(camera_id) REFERENCES cameras (id) ON DELETE RESTRICT, \n'
 '\tFOREIGN KEY(detector_model_version_id) REFERENCES model_versions (id) ON DELETE RESTRICT, \n'
 '\tFOREIGN KEY(taxonomy_version) REFERENCES study_taxonomies (version) ON DELETE RESTRICT\n'
 ')\n'
 '\n',
 '\n'
 'CREATE TABLE study_assessments (\n'
 '\tevent_id UUID NOT NULL, \n'
 '\tcamera_id UUID NOT NULL, \n'
 '\tsession_id UUID NOT NULL, \n'
 '\tsource_track_id BIGINT NOT NULL, \n'
 '\tsource_frame_id BIGINT NOT NULL, \n'
 '\tassessment_revision BIGINT NOT NULL, \n'
 '\tassessment_status VARCHAR(24) NOT NULL, \n'
 '\tstudy_class VARCHAR(2), \n'
 '\tobserved_label VARCHAR(24) NOT NULL, \n'
 '\tcompleted_at TIMESTAMP WITH TIME ZONE NOT NULL, \n'
 '\tpayload JSONB NOT NULL, \n'
 '\tpayload_sha256 VARCHAR(64) NOT NULL, \n'
 '\tcreated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n'
 '\tPRIMARY KEY (event_id), \n'
 '\tFOREIGN KEY(camera_id, session_id) REFERENCES assessment_contexts (camera_id, session_id) ON '
 'DELETE RESTRICT, \n'
 '\tCONSTRAINT uq_assessment_producer_revision UNIQUE (camera_id, session_id, '
 'assessment_revision), \n'
 '\tCONSTRAINT ck_assessment_status CHECK (assessment_status IN '
 "('pending','classified','unknown','review_required','not_applicable','error')), \n"
 "\tCONSTRAINT ck_assessment_status_class CHECK ((assessment_status = 'classified' AND study_class "
 "IS NOT NULL) OR (assessment_status <> 'classified' AND study_class IS NULL)), \n"
 "\tCONSTRAINT ck_assessment_generic_applicability CHECK ((observed_label IN ('person','bicycle') "
 "AND assessment_status = 'not_applicable') OR (observed_label IN "
 "('car','motorcycle','bus','truck') AND assessment_status <> 'not_applicable')), \n"
 '\tCONSTRAINT ck_assessment_identity_positive CHECK (assessment_revision > 0 AND source_track_id '
 '> 0 AND source_frame_id >= 0), \n'
 '\tCONSTRAINT ck_assessment_payload_bounded CHECK (octet_length(payload::text) <= 32768), \n'
 '\tFOREIGN KEY(study_class) REFERENCES study_classes (code) ON DELETE RESTRICT\n'
 ')\n'
 '\n',
 'CREATE INDEX ix_assessment_camera_session_track ON study_assessments (camera_id, session_id, '
 'source_track_id)',
 '\n'
 'CREATE TABLE assessment_deliveries (\n'
 '\tevent_id UUID NOT NULL, \n'
 '\ttrack_id UUID, \n'
 '\tstate VARCHAR(16) NOT NULL, \n'
 '\tattempts INTEGER NOT NULL, \n'
 '\tactive_age_seconds FLOAT NOT NULL, \n'
 '\tchecked_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n'
 '\treason VARCHAR(128), \n'
 '\tPRIMARY KEY (event_id), \n'
 "\tCONSTRAINT ck_assessment_delivery_state CHECK (state IN ('pending','attached','expired')), \n"
 "\tCONSTRAINT ck_assessment_delivery_track CHECK ((state = 'attached' AND track_id IS NOT NULL) "
 "OR (state <> 'attached' AND track_id IS NULL)), \n"
 '\tFOREIGN KEY(event_id) REFERENCES study_assessments (event_id) ON DELETE RESTRICT, \n'
 '\tFOREIGN KEY(track_id) REFERENCES vehicle_tracks (id) ON DELETE RESTRICT\n'
 ')\n'
 '\n',
 'CREATE INDEX ix_assessment_delivery_pending ON assessment_deliveries (state, checked_at)',
 '\n'
 'CREATE TABLE current_study_assessments (\n'
 '\ttrack_id UUID NOT NULL, \n'
 '\tevent_id UUID NOT NULL, \n'
 '\tassessment_revision BIGINT NOT NULL, \n'
 '\tPRIMARY KEY (track_id), \n'
 '\tFOREIGN KEY(track_id) REFERENCES vehicle_tracks (id) ON DELETE RESTRICT, \n'
 '\tUNIQUE (event_id), \n'
 '\tFOREIGN KEY(event_id) REFERENCES study_assessments (event_id) ON DELETE RESTRICT\n'
 ')\n'
 '\n',
 'CREATE FUNCTION assessment_reject_mutation() RETURNS trigger LANGUAGE plpgsql AS $$\n'
 "    BEGIN RAISE EXCEPTION 'immutable assessment history/context'; END; $$",
 'CREATE TRIGGER immutable_assessment_contexts BEFORE UPDATE OR DELETE ON assessment_contexts FOR '
 'EACH ROW EXECUTE FUNCTION assessment_reject_mutation()',
 'CREATE TRIGGER immutable_study_taxonomies BEFORE UPDATE OR DELETE ON study_taxonomies FOR EACH '
 'ROW EXECUTE FUNCTION assessment_reject_mutation()',
 'CREATE TRIGGER immutable_study_classes BEFORE UPDATE OR DELETE ON study_classes FOR EACH ROW '
 'EXECUTE FUNCTION assessment_reject_mutation()',
 'CREATE TRIGGER immutable_study_assessments BEFORE UPDATE OR DELETE ON study_assessments FOR EACH '
 'ROW EXECUTE FUNCTION assessment_reject_mutation()',
 'CREATE FUNCTION assessment_check_event_context() RETURNS trigger LANGUAGE plpgsql AS $$\n'
 '    BEGIN\n'
 '      IF NOT EXISTS (SELECT 1 FROM assessment_contexts c\n'
 '        WHERE c.camera_id=NEW.camera_id AND c.session_id=NEW.session_id\n'
 "          AND NEW.payload->>'camera_id'=NEW.camera_id::text\n"
 "          AND NEW.payload->>'session_id'=NEW.session_id::text\n"
 "          AND NEW.payload->>'event_id'=NEW.event_id::text\n"
 "          AND NEW.payload->>'source_track_id'=NEW.source_track_id::text\n"
 "          AND NEW.payload->>'source_frame_id'=NEW.source_frame_id::text\n"
 "          AND NEW.payload->>'assessment_revision'=NEW.assessment_revision::text\n"
 "          AND NEW.payload->>'assessment_status'=NEW.assessment_status\n"
 "          AND (NEW.payload->>'study_class') IS NOT DISTINCT FROM NEW.study_class\n"
 "          AND NEW.payload->>'observed_label'=NEW.observed_label\n"
 "          AND NEW.payload->>'bundle_id'=c.bundle_id::text\n"
 "          AND NEW.payload->>'classifier_model_version'=c.classifier_model_version\n"
 "          AND NEW.payload->>'taxonomy_version'=c.taxonomy_version\n"
 "          AND NEW.payload->'provenance'=c.provenance\n"
 "      ) THEN RAISE EXCEPTION 'assessment event/context metadata mismatch'; END IF;\n"
 '      RETURN NEW;\n'
 '    END; $$',
 'CREATE TRIGGER coherent_study_assessments BEFORE INSERT ON study_assessments FOR EACH ROW '
 'EXECUTE FUNCTION assessment_check_event_context()',
 'CREATE FUNCTION assessment_check_attachment() RETURNS trigger LANGUAGE plpgsql AS $$\n'
 '    BEGIN\n'
 '      IF NEW.track_id IS NOT NULL AND NOT EXISTS (\n'
 '        SELECT 1 FROM study_assessments a JOIN vehicle_tracks t\n'
 '          ON t.camera_id=a.camera_id AND t.session_id=a.session_id AND '
 't.source_track_id=a.source_track_id\n'
 '        JOIN assessment_contexts c ON c.camera_id=a.camera_id AND c.session_id=a.session_id\n'
 '        WHERE a.event_id=NEW.event_id AND t.id=NEW.track_id AND '
 't.model_version_id=c.detector_model_version_id\n'
 "      ) THEN RAISE EXCEPTION 'assessment attachment identity mismatch'; END IF;\n"
 "      IF TG_TABLE_NAME='current_study_assessments' THEN\n"
 '        IF NOT EXISTS (SELECT 1 FROM study_assessments a WHERE a.event_id=NEW.event_id\n'
 '          AND a.assessment_revision=NEW.assessment_revision) THEN\n'
 "          RAISE EXCEPTION 'assessment projection revision mismatch'; END IF;\n"
 "        IF TG_OP='UPDATE' AND NEW.assessment_revision <= OLD.assessment_revision THEN\n"
 "          RAISE EXCEPTION 'assessment projection revision must increase'; END IF;\n"
 '      END IF;\n'
 '      RETURN NEW;\n'
 '    END; $$',
 'CREATE TRIGGER coherent_assessment_deliveries BEFORE INSERT OR UPDATE ON assessment_deliveries '
 'FOR EACH ROW EXECUTE FUNCTION assessment_check_attachment()',
 'CREATE TRIGGER coherent_current_study_assessments BEFORE INSERT OR UPDATE ON '
 'current_study_assessments FOR EACH ROW EXECUTE FUNCTION assessment_check_attachment()']


def upgrade():
    for statement in STATEMENTS:
        op.execute(statement)
    op.execute("INSERT INTO study_classes (code) VALUES ('LV'),('MV'),('HV'),('MC')")


def downgrade():
    op.drop_table('current_study_assessments')
    op.drop_table('assessment_deliveries')
    op.drop_table('study_assessments')
    op.drop_table('assessment_contexts')
    op.drop_table('study_taxonomies')
    op.drop_table('study_classes')
    op.drop_table('assessment_quarantine')
    op.execute("DROP FUNCTION assessment_check_attachment()")
    op.execute("DROP FUNCTION assessment_check_event_context()")
    op.execute("DROP FUNCTION assessment_reject_mutation()")
