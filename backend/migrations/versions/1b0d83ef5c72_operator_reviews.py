"""Append-only attributed operator assignments for the private prototype.

Revision ID: 1b0d83ef5c72
Revises: 0a9c72de4b61
No original database rollout is performed by preparing this artifact.
"""
from alembic import op

revision = '1b0d83ef5c72'
down_revision = '0a9c72de4b61'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TABLE operator_reviews (
        operation_id UUID PRIMARY KEY,
        track_id UUID NOT NULL REFERENCES vehicle_tracks(id) ON DELETE RESTRICT,
        review_revision BIGINT NOT NULL, schema_version INTEGER NOT NULL,
        canonical_request_sha256 VARCHAR(64) NOT NULL,
        target_identity JSONB NOT NULL, target_identity_sha256 VARCHAR(64) NOT NULL,
        study_class VARCHAR(2) NULL, status VARCHAR(16) NOT NULL,
        actor VARCHAR(120) NOT NULL, entry_origin VARCHAR(32) NOT NULL,
        reason VARCHAR(1024) NOT NULL, recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        observed_label VARCHAR(24) NULL,
        test_only BOOLEAN NOT NULL, field_accepted BOOLEAN NOT NULL,
        CONSTRAINT uq_operator_review_track_revision UNIQUE(track_id,review_revision),
        CONSTRAINT ck_operator_review_version CHECK(review_revision > 0 AND schema_version = 1),
        CONSTRAINT ck_operator_review_class CHECK(
            (status = 'assigned' AND study_class IS NOT NULL AND study_class IN ('LV','MV','HV','MC'))
            OR (status = 'unresolved' AND study_class IS NULL)),
        CONSTRAINT ck_operator_review_text CHECK(length(btrim(actor)) BETWEEN 1 AND 120
            AND actor !~ '[[:cntrl:]]' AND length(btrim(reason)) BETWEEN 1 AND 1024),
        CONSTRAINT ck_operator_review_origin CHECK(
            entry_origin IN ('operator_entry','automated_walkthrough','synthetic_fixture')
            AND (entry_origin <> 'automated_walkthrough' OR actor = 'Automated prototype walkthrough')),
        CONSTRAINT ck_operator_review_flags CHECK(test_only IS TRUE AND field_accepted IS FALSE),
        CONSTRAINT ck_operator_review_hashes CHECK(canonical_request_sha256 ~ '^[0-9a-f]{64}$'
            AND target_identity_sha256 ~ '^[0-9a-f]{64}$'),
        CONSTRAINT ck_operator_review_identity CHECK(COALESCE(jsonb_typeof(target_identity) = 'object'
            AND target_identity ?& ARRAY['track_id','camera_id','session_id','source_track_id','detector_model_id'], FALSE))
    )""")
    op.execute("""CREATE OR REPLACE FUNCTION operator_review_reject_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN RAISE EXCEPTION 'operator review history is immutable'; END; $$""")
    op.execute('CREATE TRIGGER immutable_operator_reviews BEFORE UPDATE OR DELETE ON operator_reviews FOR EACH ROW EXECUTE FUNCTION operator_review_reject_mutation()')
    op.execute("""CREATE OR REPLACE FUNCTION operator_review_check_target() RETURNS trigger LANGUAGE plpgsql AS $$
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
    END; $$""")
    op.execute('CREATE TRIGGER coherent_operator_review_target BEFORE INSERT ON operator_reviews FOR EACH ROW EXECUTE FUNCTION operator_review_check_target()')


def downgrade():
    raise RuntimeError('Operator review history is durable; use a reviewed archival migration')
