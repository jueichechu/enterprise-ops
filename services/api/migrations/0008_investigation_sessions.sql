BEGIN;

CREATE TABLE enterpriseops_workflow.investigation_sessions (
    token_digest bytea PRIMARY KEY CHECK (octet_length(token_digest) = 32),
    issuer text NOT NULL CHECK (issuer <> ''),
    subject text NOT NULL CHECK (subject <> ''),
    expires_at timestamptz NOT NULL
);

ALTER TABLE enterpriseops_workflow.investigation_sessions ENABLE ROW LEVEL SECURITY;

ALTER TABLE enterpriseops_workflow.approval_run_sessions
    ADD COLUMN investigation_session_digest bytea
        REFERENCES enterpriseops_workflow.investigation_sessions (token_digest) ON DELETE CASCADE;

CREATE INDEX approval_sessions_by_investigation_session
    ON enterpriseops_workflow.approval_run_sessions (investigation_session_digest)
    WHERE investigation_session_digest IS NOT NULL;

CREATE FUNCTION enterpriseops_workflow.issue_investigation_session(
    verified_issuer text, verified_subject text, digest bytea, identity_expires_at timestamptz
)
RETURNS timestamptz LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    INSERT INTO enterpriseops_workflow.investigation_sessions (token_digest, issuer, subject, expires_at)
    SELECT digest, verified_issuer, verified_subject,
           LEAST(identity_expires_at, clock_timestamp() + interval '15 minutes')
     WHERE identity_expires_at > clock_timestamp()
    RETURNING expires_at
$$;

CREATE FUNCTION enterpriseops_workflow.list_assigned_investigations(
    digest bytea, after_run uuid, after_action uuid
)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    signed_in enterpriseops_workflow.investigation_sessions%ROWTYPE;
    member enterpriseops_workflow.identity_run_memberships%ROWTYPE;
    page jsonb := '[]'::jsonb;
    batch jsonb;
BEGIN
    SELECT * INTO signed_in FROM enterpriseops_workflow.investigation_sessions
     WHERE token_digest = digest AND expires_at > clock_timestamp()
     FOR SHARE;
    IF NOT FOUND THEN RETURN NULL; END IF;

    FOR member IN
        SELECT membership.* FROM enterpriseops_workflow.identity_run_memberships AS membership
         WHERE (membership.issuer, membership.subject) = (signed_in.issuer, signed_in.subject)
           AND (after_run IS NULL OR membership.run_id >= after_run)
         ORDER BY membership.run_id
         FOR SHARE
    LOOP
        -- Preserve proposal RLS while projecting the exact scopes selected by membership.
        PERFORM set_config('enterpriseops.tenant_id', member.tenant_id, true),
                set_config('enterpriseops.environment', member.environment, true),
                set_config('enterpriseops.run_id', member.run_id::text, true);
        SELECT COALESCE(jsonb_agg(to_jsonb(item) ORDER BY item.action_id), '[]'::jsonb)
          INTO batch
          FROM (
              SELECT proposal.tenant_id, proposal.environment, proposal.run_id, proposal.action_id,
                     proposal.proposal->>'service_id' AS service_id, proposal.proposal->'evidence_refs' AS evidence_refs
                FROM enterpriseops_workflow.rollback_proposals AS proposal
               WHERE (proposal.tenant_id, proposal.environment, proposal.run_id)
                     = (member.tenant_id, member.environment, member.run_id)
                 AND (after_run IS NULL OR member.run_id > after_run OR proposal.action_id > after_action)
               ORDER BY proposal.action_id
               LIMIT 51 - jsonb_array_length(page)
          ) AS item;
        page := page || batch;
        EXIT WHEN jsonb_array_length(page) = 51;
    END LOOP;
    PERFORM set_config('enterpriseops.tenant_id', '', true),
            set_config('enterpriseops.environment', '', true),
            set_config('enterpriseops.run_id', '', true);
    RETURN CASE WHEN signed_in.expires_at > clock_timestamp() THEN page END;
END
$$;

CREATE FUNCTION enterpriseops_workflow.open_assigned_investigation(
    digest bytea, requested_run uuid, requested_action uuid, review_digest bytea
)
RETURNS TABLE (active boolean, expires_at timestamptz) LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    signed_in enterpriseops_workflow.investigation_sessions%ROWTYPE;
    member enterpriseops_workflow.identity_run_memberships%ROWTYPE;
BEGIN
    SELECT session.* INTO signed_in FROM enterpriseops_workflow.investigation_sessions AS session
     WHERE session.token_digest = digest AND session.expires_at > clock_timestamp()
     FOR SHARE;
    active := FOUND;
    IF active THEN
        SELECT membership.* INTO member FROM enterpriseops_workflow.identity_run_memberships AS membership
         WHERE (membership.issuer, membership.subject, membership.run_id) = (signed_in.issuer, signed_in.subject, requested_run)
         FOR SHARE;
    END IF;
    IF member.run_id IS NOT NULL THEN
        PERFORM set_config('enterpriseops.tenant_id', member.tenant_id, true),
                set_config('enterpriseops.environment', member.environment, true),
                set_config('enterpriseops.run_id', member.run_id::text, true);
        INSERT INTO enterpriseops_workflow.approval_run_sessions AS review
                    (token_digest, tenant_id, environment, run_id, principal_id, expires_at,
                     identity_issuer, identity_subject, investigation_session_digest)
        SELECT review_digest, member.tenant_id, member.environment, member.run_id, member.principal_id,
               signed_in.expires_at, member.issuer, member.subject, signed_in.token_digest
          FROM enterpriseops_workflow.rollback_proposals AS proposal
         WHERE (proposal.tenant_id, proposal.environment, proposal.run_id, proposal.action_id)
               = (member.tenant_id, member.environment, member.run_id, requested_action)
           AND signed_in.expires_at > clock_timestamp()
        RETURNING review.expires_at INTO expires_at;
        PERFORM set_config('enterpriseops.tenant_id', '', true),
                set_config('enterpriseops.environment', '', true),
                set_config('enterpriseops.run_id', '', true);
    END IF;
    active := active AND signed_in.expires_at > clock_timestamp();
    RETURN NEXT;
END
$$;

CREATE FUNCTION enterpriseops_workflow.end_investigation_session(digest bytea)
RETURNS void LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    DELETE FROM enterpriseops_workflow.investigation_sessions WHERE token_digest = digest
$$;

REVOKE ALL ON FUNCTION
    enterpriseops_workflow.issue_investigation_session(text, text, bytea, timestamptz),
    enterpriseops_workflow.list_assigned_investigations(bytea, uuid, uuid),
    enterpriseops_workflow.open_assigned_investigation(bytea, uuid, uuid, bytea),
    enterpriseops_workflow.end_investigation_session(bytea)
FROM PUBLIC;

COMMIT;
