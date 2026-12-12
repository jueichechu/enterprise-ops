BEGIN;
ALTER TABLE enterpriseops_workflow.evidence_summary_calls
    ADD COLUMN purpose text NOT NULL DEFAULT 'summary' CHECK (purpose IN ('summary','tool_choice')),
    ADD COLUMN tool_result jsonb;
COMMIT;
