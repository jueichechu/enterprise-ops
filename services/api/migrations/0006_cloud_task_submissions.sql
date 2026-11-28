BEGIN;

ALTER TABLE enterpriseops_workflow.dispatch_outbox
    ADD COLUMN cloud_task_name text,
    ADD COLUMN submitted_at timestamptz,
    ADD CONSTRAINT cloud_task_submission_complete CHECK (
        (cloud_task_name IS NULL AND submitted_at IS NULL)
        OR (cloud_task_name IS NOT NULL AND cloud_task_name <> '' AND submitted_at IS NOT NULL)
    );

CREATE INDEX dispatch_unsubmitted_by_run
    ON enterpriseops_workflow.dispatch_outbox (tenant_id, environment, run_id, enqueued_at, task_id)
    WHERE submitted_at IS NULL AND completed_at IS NULL;

COMMIT;
