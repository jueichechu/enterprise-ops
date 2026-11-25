BEGIN;

ALTER TABLE enterpriseops_workflow.dispatch_outbox
    ADD COLUMN lease_version bigint NOT NULL DEFAULT 0,
    ADD COLUMN lease_expires_at timestamptz,
    ADD COLUMN completed_at timestamptz,
    ADD COLUMN result jsonb,
    ADD CONSTRAINT dispatch_state_valid CHECK (
        (lease_version = 0 AND lease_expires_at IS NULL AND completed_at IS NULL AND result IS NULL)
        OR (lease_version > 0 AND lease_expires_at IS NOT NULL AND completed_at IS NULL AND result IS NULL)
        OR (lease_version > 0 AND lease_expires_at IS NULL AND completed_at IS NOT NULL
            AND result IS NOT NULL AND jsonb_typeof(result) = 'object')
    );

COMMIT;
