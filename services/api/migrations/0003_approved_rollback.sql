BEGIN;

CREATE FUNCTION enterpriseops_workflow.in_run_scope(tenant text, target_environment text, target_run uuid)
RETURNS boolean LANGUAGE sql STABLE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT tenant = current_setting('enterpriseops.tenant_id', true)
       AND target_environment = current_setting('enterpriseops.environment', true)
       AND target_run::text = current_setting('enterpriseops.run_id', true)
$$;

CREATE TABLE enterpriseops_workflow.simulator_permissions (
    tenant_id text NOT NULL,
    environment text NOT NULL,
    run_id uuid NOT NULL,
    principal_id uuid NOT NULL,
    permission text NOT NULL CHECK (permission IN ('propose', 'approve', 'execute', 'verify')),
    PRIMARY KEY (tenant_id, environment, run_id, principal_id, permission)
);

CREATE TABLE enterpriseops_workflow.simulator_deployments (
    tenant_id text NOT NULL,
    environment text NOT NULL,
    run_id uuid NOT NULL,
    service_id text NOT NULL,
    release text NOT NULL,
    rollback_release text NOT NULL,
    revision bigint NOT NULL CHECK (revision > 0),
    healthy boolean NOT NULL,
    rollback_healthy boolean NOT NULL,
    PRIMARY KEY (tenant_id, environment, run_id, service_id)
);

CREATE TABLE enterpriseops_workflow.rollback_proposals (
    tenant_id text NOT NULL,
    environment text NOT NULL,
    run_id uuid NOT NULL,
    action_id uuid NOT NULL,
    version bigint NOT NULL CHECK (version > 0),
    fingerprint text NOT NULL,
    proposal jsonb NOT NULL CHECK (jsonb_typeof(proposal) = 'object'),
    PRIMARY KEY (tenant_id, environment, run_id, action_id)
);

CREATE TABLE enterpriseops_workflow.rollback_decisions (
    tenant_id text NOT NULL,
    environment text NOT NULL,
    run_id uuid NOT NULL,
    action_id uuid NOT NULL,
    version bigint NOT NULL CHECK (version > 0),
    fingerprint text NOT NULL,
    proposal jsonb NOT NULL CHECK (jsonb_typeof(proposal) = 'object'),
    approver_id uuid NOT NULL,
    decision text NOT NULL CHECK (decision IN ('approved', 'rejected')),
    decided_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    revoked_at timestamptz,
    PRIMARY KEY (tenant_id, environment, run_id, action_id, version),
    FOREIGN KEY (tenant_id, environment, run_id, action_id)
        REFERENCES enterpriseops_workflow.rollback_proposals (tenant_id, environment, run_id, action_id)
);

CREATE TABLE enterpriseops_workflow.rollback_receipts (
    tenant_id text NOT NULL,
    environment text NOT NULL,
    run_id uuid NOT NULL,
    operation_id uuid NOT NULL,
    action_id uuid NOT NULL,
    version bigint NOT NULL,
    fingerprint text NOT NULL,
    executor_id uuid NOT NULL,
    service_id text NOT NULL,
    previous_release text NOT NULL,
    release text NOT NULL,
    revision bigint NOT NULL CHECK (revision > 0),
    executed_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    PRIMARY KEY (tenant_id, environment, run_id, operation_id),
    UNIQUE (tenant_id, environment, run_id, action_id, version),
    FOREIGN KEY (tenant_id, environment, run_id, action_id, version)
        REFERENCES enterpriseops_workflow.rollback_decisions (tenant_id, environment, run_id, action_id, version),
    FOREIGN KEY (tenant_id, environment, run_id, service_id)
        REFERENCES enterpriseops_workflow.simulator_deployments (tenant_id, environment, run_id, service_id)
);

ALTER TABLE enterpriseops_workflow.simulator_permissions ENABLE ROW LEVEL SECURITY;
ALTER TABLE enterpriseops_workflow.simulator_permissions FORCE ROW LEVEL SECURITY;
CREATE POLICY simulator_permission_scope ON enterpriseops_workflow.simulator_permissions
    USING (enterpriseops_workflow.in_run_scope(tenant_id, environment, run_id));

ALTER TABLE enterpriseops_workflow.simulator_deployments ENABLE ROW LEVEL SECURITY;
ALTER TABLE enterpriseops_workflow.simulator_deployments FORCE ROW LEVEL SECURITY;
CREATE POLICY simulator_deployment_scope ON enterpriseops_workflow.simulator_deployments
    USING (enterpriseops_workflow.in_run_scope(tenant_id, environment, run_id));

ALTER TABLE enterpriseops_workflow.rollback_proposals ENABLE ROW LEVEL SECURITY;
ALTER TABLE enterpriseops_workflow.rollback_proposals FORCE ROW LEVEL SECURITY;
CREATE POLICY rollback_proposal_scope ON enterpriseops_workflow.rollback_proposals
    USING (enterpriseops_workflow.in_run_scope(tenant_id, environment, run_id));

ALTER TABLE enterpriseops_workflow.rollback_decisions ENABLE ROW LEVEL SECURITY;
ALTER TABLE enterpriseops_workflow.rollback_decisions FORCE ROW LEVEL SECURITY;
CREATE POLICY rollback_decision_scope ON enterpriseops_workflow.rollback_decisions
    USING (enterpriseops_workflow.in_run_scope(tenant_id, environment, run_id));

ALTER TABLE enterpriseops_workflow.rollback_receipts ENABLE ROW LEVEL SECURITY;
ALTER TABLE enterpriseops_workflow.rollback_receipts FORCE ROW LEVEL SECURITY;
CREATE POLICY rollback_receipt_scope ON enterpriseops_workflow.rollback_receipts
    USING (enterpriseops_workflow.in_run_scope(tenant_id, environment, run_id));

-- Serialize with permission removal without granting runtime roles permission-table writes.
CREATE FUNCTION enterpriseops_workflow.lock_simulator_permission(subject uuid, requested text)
RETURNS boolean LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT EXISTS (
        SELECT 1 FROM enterpriseops_workflow.simulator_permissions AS grant_row
        WHERE grant_row.tenant_id = current_setting('enterpriseops.tenant_id', true)
          AND grant_row.environment = current_setting('enterpriseops.environment', true)
          AND grant_row.run_id::text = current_setting('enterpriseops.run_id', true)
          AND grant_row.principal_id = subject AND grant_row.permission = requested
        FOR SHARE
    )
$$;

REVOKE ALL ON FUNCTION enterpriseops_workflow.lock_simulator_permission(uuid, text) FROM PUBLIC;

COMMIT;
