BEGIN;
CREATE TABLE enterpriseops_workflow.investigation_sources (
    tenant_id text NOT NULL,
    environment text NOT NULL,
    run_id uuid NOT NULL,
    action_id uuid NOT NULL,
    source_ref text NOT NULL,
    source_kind text NOT NULL CHECK (source_kind IN ('incident','runbook')),
    source_version text NOT NULL CHECK (source_version ~ '^[a-f0-9]{64}$'),
    title text NOT NULL,
    body text NOT NULL,
    terms tsvector GENERATED ALWAYS AS (
        setweight(to_tsvector('english', title), 'A') || setweight(to_tsvector('english', body), 'B')
    ) STORED,
    PRIMARY KEY (tenant_id, environment, run_id, action_id, source_ref),
    FOREIGN KEY (tenant_id, environment, run_id, action_id)
        REFERENCES enterpriseops_workflow.rollback_proposals (tenant_id, environment, run_id, action_id)
);
CREATE INDEX investigation_source_terms ON enterpriseops_workflow.investigation_sources USING gin (terms);
ALTER TABLE enterpriseops_workflow.investigation_sources ENABLE ROW LEVEL SECURITY;
ALTER TABLE enterpriseops_workflow.investigation_sources FORCE ROW LEVEL SECURITY;
CREATE POLICY investigation_source_scope ON enterpriseops_workflow.investigation_sources
    USING (enterpriseops_workflow.in_run_scope(tenant_id, environment, run_id));
COMMIT;
