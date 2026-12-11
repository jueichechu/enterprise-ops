BEGIN;
CREATE TABLE enterpriseops_workflow.investigation_vectors (
    tenant_id text NOT NULL,
    environment text NOT NULL,
    run_id uuid NOT NULL,
    action_id uuid NOT NULL,
    source_ref text NOT NULL,
    source_version text NOT NULL,
    model_id text NOT NULL,
    embedding public.vector(384) NOT NULL,
    PRIMARY KEY (tenant_id, environment, run_id, action_id, source_ref, model_id),
    FOREIGN KEY (tenant_id, environment, run_id, action_id, source_ref)
        REFERENCES enterpriseops_workflow.investigation_sources ON DELETE CASCADE
);
ALTER TABLE enterpriseops_workflow.investigation_vectors ENABLE ROW LEVEL SECURITY;
ALTER TABLE enterpriseops_workflow.investigation_vectors FORCE ROW LEVEL SECURITY;
CREATE POLICY investigation_vector_scope ON enterpriseops_workflow.investigation_vectors
    USING (enterpriseops_workflow.in_run_scope(tenant_id, environment, run_id));
COMMIT;
