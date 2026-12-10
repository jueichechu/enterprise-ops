BEGIN;

CREATE TABLE enterpriseops_workflow.readiness_reports (
    tenant_id text NOT NULL,
    environment text NOT NULL,
    run_id uuid NOT NULL,
    action_id uuid NOT NULL,
    assessment_id uuid NOT NULL,
    evidence_hash text NOT NULL CHECK (length(evidence_hash) = 64),
    saved_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    report jsonb NOT NULL CHECK (
        jsonb_typeof(report) = 'object' AND report ?& ARRAY['tenant','environment','checks','table','source','etag']
        AND report->>'tenant' = tenant_id AND report->>'environment' = environment
    ),
    PRIMARY KEY (tenant_id, environment, run_id, action_id, assessment_id),
    FOREIGN KEY (tenant_id, environment, run_id, action_id)
        REFERENCES enterpriseops_workflow.rollback_proposals (tenant_id, environment, run_id, action_id)
);
CREATE INDEX readiness_reports_history
    ON enterpriseops_workflow.readiness_reports (tenant_id, environment, run_id, action_id, saved_at DESC, assessment_id DESC);
ALTER TABLE enterpriseops_workflow.readiness_reports ENABLE ROW LEVEL SECURITY;
ALTER TABLE enterpriseops_workflow.readiness_reports FORCE ROW LEVEL SECURITY;
CREATE POLICY readiness_scope ON enterpriseops_workflow.readiness_reports
    USING (enterpriseops_workflow.in_run_scope(tenant_id, environment, run_id));

COMMIT;
