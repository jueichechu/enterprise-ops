BEGIN;
-- Additional inference requires a separate operator-issued grant for each step.
ALTER TABLE enterpriseops_workflow.evidence_summary_calls
    ADD COLUMN decision_step smallint NOT NULL DEFAULT 1,
    ADD COLUMN decision_limit smallint NOT NULL DEFAULT 1,
    ADD CONSTRAINT incident_decision_bounds CHECK (
        decision_step BETWEEN 1 AND decision_limit AND decision_limit BETWEEN 1 AND 5
        AND (decision_limit = 1 OR (purpose = 'tool_choice' AND reuse_group IS NULL))
    ),
    DROP CONSTRAINT evidence_summary_calls_tenant_id_environment_run_id_action__key,
    ADD CONSTRAINT one_call_per_step UNIQUE (tenant_id,environment,run_id,action_id,fingerprint,decision_step);
COMMIT;
