BEGIN;
ALTER TABLE enterpriseops_workflow.evidence_summary_calls
    ADD COLUMN reuse_group uuid,
    ADD COLUMN context_key text,
    ADD COLUMN reused_from uuid REFERENCES enterpriseops_workflow.evidence_summary_calls(call_id),
    ADD CONSTRAINT summary_reuse_only CHECK (
        reused_from IS NULL OR (purpose='summary' AND state='completed' AND usage IS NULL
            AND started_at IS NULL AND summary IS NULL AND reuse_group IS NOT NULL AND context_key IS NOT NULL)
    );
COMMIT;
