BEGIN;
CREATE TABLE enterpriseops_workflow.readiness_profiles (
    tenant_id text NOT NULL,
    environment text NOT NULL,
    run_id uuid NOT NULL,
    action_id uuid NOT NULL,
    assessment_id uuid NOT NULL,
    contract_hash text NOT NULL CHECK (length(contract_hash) = 64),
    evidence_hash text NOT NULL CHECK (length(evidence_hash) = 64),
    profile jsonb NOT NULL CHECK (
        jsonb_typeof(profile) = 'object' AND profile ?& ARRAY['tenant','environment','source','checks','table','etag']
        AND profile->>'tenant' = tenant_id AND profile->>'environment' = environment
    ),
    PRIMARY KEY (tenant_id, environment, run_id, action_id, assessment_id),
    FOREIGN KEY (tenant_id, environment, run_id, action_id)
        REFERENCES enterpriseops_workflow.rollback_proposals (tenant_id, environment, run_id, action_id)
);
ALTER TABLE enterpriseops_workflow.readiness_profiles ENABLE ROW LEVEL SECURITY;
ALTER TABLE enterpriseops_workflow.readiness_profiles FORCE ROW LEVEL SECURITY;
CREATE POLICY readiness_profile_scope ON enterpriseops_workflow.readiness_profiles
    USING (enterpriseops_workflow.in_run_scope(tenant_id, environment, run_id));
COMMIT;
