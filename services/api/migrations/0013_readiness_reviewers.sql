BEGIN;
CREATE TABLE enterpriseops_workflow.readiness_reviewers (
    tenant_id text NOT NULL,
    environment text NOT NULL,
    run_id uuid NOT NULL,
    action_id uuid NOT NULL,
    assessment_id uuid NOT NULL,
    principal_id uuid NOT NULL,
    PRIMARY KEY (tenant_id, environment, run_id, action_id, assessment_id, principal_id),
    FOREIGN KEY (tenant_id, environment, run_id, action_id, assessment_id)
        REFERENCES enterpriseops_workflow.readiness_profiles
);
ALTER TABLE enterpriseops_workflow.readiness_reviewers ENABLE ROW LEVEL SECURITY;
ALTER TABLE enterpriseops_workflow.readiness_reviewers FORCE ROW LEVEL SECURITY;
CREATE POLICY readiness_reviewer_scope ON enterpriseops_workflow.readiness_reviewers
    USING (enterpriseops_workflow.in_run_scope(tenant_id, environment, run_id));

CREATE FUNCTION enterpriseops_workflow.lock_readiness_assignment(uuid, uuid, uuid)
RETURNS boolean LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT EXISTS (SELECT 1 FROM enterpriseops_workflow.readiness_reviewers
        WHERE action_id = $1 AND assessment_id = $2 AND principal_id = $3
          AND enterpriseops_workflow.in_run_scope(tenant_id, environment, run_id)
        FOR SHARE)
$$;
REVOKE ALL ON FUNCTION enterpriseops_workflow.lock_readiness_assignment(uuid,uuid,uuid) FROM PUBLIC;
COMMIT;
