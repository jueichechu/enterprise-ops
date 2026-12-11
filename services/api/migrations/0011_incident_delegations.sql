BEGIN;

CREATE TABLE enterpriseops_workflow.incident_supervisors (
    tenant_id text NOT NULL,
    environment text NOT NULL,
    run_id uuid NOT NULL,
    principal_id uuid NOT NULL,
    PRIMARY KEY (tenant_id, environment, run_id, principal_id)
);

CREATE TABLE enterpriseops_workflow.incident_delegations (
    tenant_id text NOT NULL,
    environment text NOT NULL,
    run_id uuid NOT NULL,
    principal_id uuid NOT NULL,
    operation_id uuid NOT NULL,
    action_id uuid NOT NULL,
    fingerprint text NOT NULL,
    child_id uuid NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    PRIMARY KEY (tenant_id, environment, run_id, principal_id, operation_id),
    FOREIGN KEY (tenant_id, environment, run_id, action_id)
        REFERENCES enterpriseops_workflow.rollback_proposals (tenant_id, environment, run_id, action_id)
);

ALTER TABLE enterpriseops_workflow.incident_supervisors ENABLE ROW LEVEL SECURITY;
ALTER TABLE enterpriseops_workflow.incident_supervisors FORCE ROW LEVEL SECURITY;
CREATE POLICY supervisor_scope ON enterpriseops_workflow.incident_supervisors
    USING (enterpriseops_workflow.in_run_scope(tenant_id, environment, run_id));
ALTER TABLE enterpriseops_workflow.incident_delegations ENABLE ROW LEVEL SECURITY;
ALTER TABLE enterpriseops_workflow.incident_delegations FORCE ROW LEVEL SECURITY;
CREATE POLICY delegation_scope ON enterpriseops_workflow.incident_delegations
    USING (enterpriseops_workflow.in_run_scope(tenant_id, environment, run_id));

COMMIT;
