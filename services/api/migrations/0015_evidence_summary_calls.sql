BEGIN;
-- One operator-provisioned call per immutable proposal. A committed reservation is never redispatched.
CREATE TABLE enterpriseops_workflow.evidence_summary_calls (
    call_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id text NOT NULL,
    environment text NOT NULL,
    run_id uuid NOT NULL,
    action_id uuid NOT NULL,
    fingerprint text NOT NULL,
    principal_id uuid NOT NULL,
    enabled boolean NOT NULL DEFAULT true,
    provider text NOT NULL CHECK (provider IN ('synthetic','vertex')),
    target text NOT NULL,
    state text NOT NULL DEFAULT 'ready' CHECK (state IN ('ready','reserved','completed','unavailable')),
    evidence_hash text,
    summary text,
    usage jsonb,
    started_at timestamptz,
    finished_at timestamptz,
    UNIQUE (tenant_id,environment,run_id,action_id,fingerprint),
    FOREIGN KEY (tenant_id,environment,run_id,action_id)
        REFERENCES enterpriseops_workflow.rollback_proposals (tenant_id,environment,run_id,action_id)
);
ALTER TABLE enterpriseops_workflow.evidence_summary_calls ENABLE ROW LEVEL SECURITY;
ALTER TABLE enterpriseops_workflow.evidence_summary_calls FORCE ROW LEVEL SECURITY;
CREATE POLICY summary_run_scope ON enterpriseops_workflow.evidence_summary_calls
    USING (enterpriseops_workflow.in_run_scope(tenant_id,environment,run_id));
COMMIT;
