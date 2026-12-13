GRANT USAGE ON SCHEMA enterpriseops_workflow TO demo_proposer, demo_review, demo_identity, demo_worker;

GRANT EXECUTE ON FUNCTION enterpriseops_workflow.lock_simulator_permission(uuid, text),
    enterpriseops_workflow.lock_rollback_proposal(uuid) TO demo_proposer, demo_review, demo_worker;
GRANT EXECUTE ON FUNCTION enterpriseops_workflow.resolve_approval_session(bytea, uuid) TO demo_review, demo_proposer;
GRANT EXECUTE ON FUNCTION enterpriseops_workflow.lock_replacement_target(uuid) TO demo_proposer;

GRANT SELECT, INSERT ON enterpriseops_workflow.rollback_proposals TO demo_proposer;
GRANT UPDATE (version, fingerprint, proposal) ON enterpriseops_workflow.rollback_proposals TO demo_proposer;
GRANT SELECT ON enterpriseops_workflow.rollback_decisions, enterpriseops_workflow.accepted_tasks TO demo_proposer;
GRANT SELECT (tenant_id, environment, run_id, operation_id) ON enterpriseops_workflow.rollback_receipts TO demo_proposer;

GRANT SELECT ON enterpriseops_workflow.rollback_proposals, enterpriseops_workflow.rollback_decisions TO demo_review;
GRANT INSERT ON enterpriseops_workflow.rollback_decisions, enterpriseops_workflow.dispatch_outbox TO demo_review;
GRANT SELECT, INSERT ON enterpriseops_workflow.accepted_tasks TO demo_review;
GRANT SELECT (tenant_id, environment, run_id, task_id, lease_expires_at, completed_at, result)
    ON enterpriseops_workflow.dispatch_outbox TO demo_review, demo_proposer;
GRANT SELECT (tenant_id, environment, run_id, operation_id, action_id, version, fingerprint, release, executed_at)
    ON enterpriseops_workflow.rollback_receipts TO demo_review;

GRANT EXECUTE ON FUNCTION
    enterpriseops_workflow.issue_identity_review_session(text, text, uuid, bytea, timestamptz),
    enterpriseops_workflow.issue_investigation_session(text, text, bytea, timestamptz),
    enterpriseops_workflow.list_assigned_investigations(bytea, uuid, uuid),
    enterpriseops_workflow.open_assigned_investigation(bytea, uuid, uuid, bytea),
    enterpriseops_workflow.end_investigation_session(bytea)
    TO demo_identity;

GRANT SELECT ON enterpriseops_workflow.accepted_tasks, enterpriseops_workflow.dispatch_outbox,
    enterpriseops_workflow.rollback_decisions, enterpriseops_workflow.rollback_receipts,
    enterpriseops_workflow.simulator_deployments TO demo_worker;
GRANT SELECT (tenant_id, environment, run_id, action_id, version, proposal)
    ON enterpriseops_workflow.rollback_proposals TO demo_worker;
GRANT UPDATE (lease_version, lease_expires_at, completed_at, result)
    ON enterpriseops_workflow.dispatch_outbox TO demo_worker;
GRANT INSERT ON enterpriseops_workflow.rollback_receipts TO demo_worker;
GRANT UPDATE (release, revision, healthy) ON enterpriseops_workflow.simulator_deployments TO demo_worker;

GRANT SELECT ON enterpriseops_workflow.readiness_reports TO demo_review;
GRANT SELECT ON enterpriseops_workflow.incident_supervisors TO demo_review;
GRANT SELECT, INSERT ON enterpriseops_workflow.incident_delegations TO demo_review;
GRANT SELECT ON enterpriseops_workflow.readiness_profiles TO demo_review;
GRANT INSERT ON enterpriseops_workflow.readiness_reports TO demo_review;
GRANT EXECUTE ON FUNCTION enterpriseops_workflow.lock_readiness_assignment(uuid,uuid,uuid) TO demo_review;
GRANT SELECT ON enterpriseops_workflow.investigation_sources TO demo_review;
GRANT SELECT, UPDATE (state, evidence_hash, summary, usage, started_at, finished_at, tool_result, context_key, reused_from)
    ON enterpriseops_workflow.evidence_summary_calls TO demo_review;
GRANT SELECT ON enterpriseops_workflow.source_refreshes TO demo_review;
