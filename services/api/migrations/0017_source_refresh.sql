BEGIN;
ALTER TABLE enterpriseops_workflow.investigation_sources
    ADD COLUMN origin text NOT NULL DEFAULT 'synthetic' CHECK (origin IN ('synthetic','bigquery','gcs')),
    ADD COLUMN source_updated_at timestamptz,
    ADD COLUMN indexed_at timestamptz NOT NULL DEFAULT statement_timestamp();

CREATE TABLE enterpriseops_workflow.source_refreshes (
    tenant_id text NOT NULL,
    environment text NOT NULL,
    run_id uuid NOT NULL,
    action_id uuid NOT NULL,
    refresh_id uuid NOT NULL,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    completed_at timestamptz,
    PRIMARY KEY (tenant_id,environment,run_id,action_id),
    FOREIGN KEY (tenant_id,environment,run_id,action_id)
        REFERENCES enterpriseops_workflow.rollback_proposals (tenant_id,environment,run_id,action_id)
);
ALTER TABLE enterpriseops_workflow.source_refreshes ENABLE ROW LEVEL SECURITY;
ALTER TABLE enterpriseops_workflow.source_refreshes FORCE ROW LEVEL SECURITY;
CREATE POLICY refresh_scope ON enterpriseops_workflow.source_refreshes
    USING (enterpriseops_workflow.in_run_scope(tenant_id,environment,run_id));
COMMIT;
