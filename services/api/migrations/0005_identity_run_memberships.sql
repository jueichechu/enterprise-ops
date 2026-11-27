BEGIN;

CREATE TABLE enterpriseops_workflow.identity_run_memberships (
    issuer text NOT NULL CHECK (issuer <> ''),
    subject text NOT NULL CHECK (subject <> ''),
    tenant_id text NOT NULL CHECK (tenant_id <> ''),
    environment text NOT NULL CHECK (environment <> ''),
    run_id uuid NOT NULL,
    principal_id uuid NOT NULL,
    PRIMARY KEY (issuer, subject, run_id),
    UNIQUE (issuer, subject, tenant_id, environment, run_id, principal_id)
);

ALTER TABLE enterpriseops_workflow.identity_run_memberships ENABLE ROW LEVEL SECURITY;

ALTER TABLE enterpriseops_workflow.approval_run_sessions
    ADD COLUMN identity_issuer text,
    ADD COLUMN identity_subject text,
    ADD CONSTRAINT approval_identity_complete CHECK ((identity_issuer IS NULL) = (identity_subject IS NULL)),
    ADD CONSTRAINT approval_identity_membership
        FOREIGN KEY (identity_issuer, identity_subject, tenant_id, environment, run_id, principal_id)
        REFERENCES enterpriseops_workflow.identity_run_memberships
                   (issuer, subject, tenant_id, environment, run_id, principal_id)
        ON DELETE CASCADE;

CREATE INDEX approval_sessions_by_identity
    ON enterpriseops_workflow.approval_run_sessions (identity_issuer, identity_subject, run_id)
    WHERE identity_issuer IS NOT NULL;

CREATE FUNCTION enterpriseops_workflow.issue_identity_review_session(
    verified_issuer text, verified_subject text, requested_run uuid, digest bytea, identity_expires_at timestamptz
)
RETURNS timestamptz
LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    WITH membership AS MATERIALIZED (
        SELECT issuer, subject, tenant_id, environment, run_id, principal_id
          FROM enterpriseops_workflow.identity_run_memberships
         WHERE issuer = verified_issuer AND subject = verified_subject AND run_id = requested_run
         FOR SHARE
    )
    INSERT INTO enterpriseops_workflow.approval_run_sessions
                (token_digest, tenant_id, environment, run_id, principal_id, expires_at, identity_issuer, identity_subject)
    SELECT digest, tenant_id, environment, run_id, principal_id,
           LEAST(identity_expires_at, clock_timestamp() + interval '15 minutes'), issuer, subject
      FROM membership
     WHERE identity_expires_at > clock_timestamp()
    RETURNING expires_at
$$;

REVOKE ALL ON FUNCTION enterpriseops_workflow.issue_identity_review_session(text, text, uuid, bytea, timestamptz)
    FROM PUBLIC;

COMMIT;
