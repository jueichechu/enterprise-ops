BEGIN;

ALTER TABLE enterpriseops_workflow.dispatch_outbox
    ADD COLUMN cloud_dispatch_generation integer NOT NULL DEFAULT 0 CHECK (cloud_dispatch_generation >= 0),
    ADD COLUMN cloud_checked_at timestamptz,
    ADD COLUMN cloud_recovery_exhausted_at timestamptz,
    ADD CONSTRAINT cloud_task_recovery_requires_submission CHECK (
        submitted_at IS NOT NULL OR (cloud_checked_at IS NULL AND cloud_recovery_exhausted_at IS NULL)
    );

CREATE INDEX dispatch_reconcile_by_run
    ON enterpriseops_workflow.dispatch_outbox (
        tenant_id, environment, run_id, COALESCE(cloud_checked_at, submitted_at), task_id
    )
    WHERE submitted_at IS NOT NULL AND completed_at IS NULL AND cloud_recovery_exhausted_at IS NULL;

COMMIT;
