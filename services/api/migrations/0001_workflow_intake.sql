BEGIN;

CREATE SCHEMA enterpriseops_workflow;

CREATE TABLE enterpriseops_workflow.accepted_tasks (
    tenant_id text NOT NULL CHECK (tenant_id <> ''),
    environment text NOT NULL CHECK (environment <> ''),
    run_id uuid NOT NULL,
    operation_id uuid NOT NULL,
    task_id uuid NOT NULL DEFAULT gen_random_uuid(),
    request jsonb NOT NULL CHECK (jsonb_typeof(request) = 'object'),
    accepted_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant_id, environment, run_id, operation_id),
    UNIQUE (tenant_id, environment, run_id, task_id)
);

CREATE TABLE enterpriseops_workflow.dispatch_outbox (
    tenant_id text NOT NULL,
    environment text NOT NULL,
    run_id uuid NOT NULL,
    task_id uuid NOT NULL,
    enqueued_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant_id, environment, run_id, task_id),
    FOREIGN KEY (tenant_id, environment, run_id, task_id)
        REFERENCES enterpriseops_workflow.accepted_tasks (tenant_id, environment, run_id, task_id)
);

ALTER TABLE enterpriseops_workflow.accepted_tasks ENABLE ROW LEVEL SECURITY;
ALTER TABLE enterpriseops_workflow.accepted_tasks FORCE ROW LEVEL SECURITY;
CREATE POLICY accepted_task_scope ON enterpriseops_workflow.accepted_tasks
    USING (
        tenant_id = current_setting('enterpriseops.tenant_id', true)
        AND environment = current_setting('enterpriseops.environment', true)
        AND run_id::text = current_setting('enterpriseops.run_id', true)
    );

ALTER TABLE enterpriseops_workflow.dispatch_outbox ENABLE ROW LEVEL SECURITY;
ALTER TABLE enterpriseops_workflow.dispatch_outbox FORCE ROW LEVEL SECURITY;
CREATE POLICY dispatch_scope ON enterpriseops_workflow.dispatch_outbox
    USING (
        tenant_id = current_setting('enterpriseops.tenant_id', true)
        AND environment = current_setting('enterpriseops.environment', true)
        AND run_id::text = current_setting('enterpriseops.run_id', true)
    );

COMMIT;
