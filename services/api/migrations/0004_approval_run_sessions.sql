BEGIN;

CREATE TABLE enterpriseops_workflow.approval_run_sessions (
    token_digest bytea PRIMARY KEY CHECK (octet_length(token_digest) = 32),
    tenant_id text NOT NULL CHECK (tenant_id <> ''),
    environment text NOT NULL CHECK (environment <> ''),
    run_id uuid NOT NULL,
    principal_id uuid NOT NULL,
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz
);

ALTER TABLE enterpriseops_workflow.approval_run_sessions ENABLE ROW LEVEL SECURITY;

-- Only the owner can resolve an unscoped credential. Callers get the matching active run
-- through this function, without table access or the ability to issue their own sessions.
CREATE FUNCTION enterpriseops_workflow.resolve_approval_session(digest bytea, requested_run uuid)
RETURNS TABLE (tenant_id text, environment text, principal_id uuid, expires_at timestamptz)
LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT session.tenant_id, session.environment, session.principal_id, session.expires_at
      FROM enterpriseops_workflow.approval_run_sessions AS session
     WHERE session.token_digest = digest AND session.run_id = requested_run
       AND session.revoked_at IS NULL AND session.expires_at > clock_timestamp()
     FOR SHARE
$$;

REVOKE ALL ON FUNCTION enterpriseops_workflow.resolve_approval_session(bytea, uuid) FROM PUBLIC;

-- Reviewers lock the current version without gaining permission to change a proposal.
CREATE FUNCTION enterpriseops_workflow.lock_rollback_proposal(requested_action uuid)
RETURNS TABLE (version bigint, fingerprint text)
LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT proposal.version, proposal.fingerprint
      FROM enterpriseops_workflow.rollback_proposals AS proposal
     WHERE proposal.tenant_id = current_setting('enterpriseops.tenant_id', true)
       AND proposal.environment = current_setting('enterpriseops.environment', true)
       AND proposal.run_id::text = current_setting('enterpriseops.run_id', true)
       AND proposal.action_id = requested_action
     FOR NO KEY UPDATE
$$;

REVOKE ALL ON FUNCTION enterpriseops_workflow.lock_rollback_proposal(uuid) FROM PUBLIC;

COMMIT;
