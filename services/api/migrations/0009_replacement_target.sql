BEGIN;

-- Snapshot the current target for a replacement without granting simulator writes.
CREATE FUNCTION enterpriseops_workflow.lock_replacement_target(requested_action uuid)
RETURNS TABLE (release text, rollback_release text, revision bigint)
LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT target.release, target.rollback_release, target.revision
      FROM enterpriseops_workflow.rollback_proposals AS proposal
      JOIN enterpriseops_workflow.simulator_deployments AS target USING (tenant_id, environment, run_id)
     WHERE enterpriseops_workflow.in_run_scope(proposal.tenant_id, proposal.environment, proposal.run_id)
       AND proposal.action_id = requested_action AND target.service_id = proposal.proposal->>'service_id'
     FOR SHARE OF target
$$;

REVOKE ALL ON FUNCTION enterpriseops_workflow.lock_replacement_target(uuid) FROM PUBLIC;

COMMIT;
