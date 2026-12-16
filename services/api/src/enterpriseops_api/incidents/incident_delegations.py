"""Resolve one authorized supervisor operation to its incident checkpoint."""
from uuid import UUID

from fastapi import APIRouter, Response
from pydantic import BaseModel, ConfigDict

from enterpriseops_api.approvals.approval_api import Credential, _proposal_view, _session, approval_error


class DelegationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: UUID


class IncidentDelegation(BaseModel):
    child_id: UUID
    operation_id: UUID
    run_id: UUID
    action_id: UUID
    fingerprint: str


def create_delegation_router(dsn: str) -> APIRouter:
    router = APIRouter()

    @router.post("/v1/approval-runs/{run_id}/proposals/{action_id}/incident-delegations")
    def delegate(run_id: UUID, action_id: UUID, body: DelegationRequest, credentials: Credential,
                 response: Response) -> IncidentDelegation:
        with _session(dsn, run_id, credentials) as (cursor, session):
            principal = (*session.scope.key, session.principal_id)
            allowed = cursor.execute(
                """SELECT 1 FROM enterpriseops_workflow.incident_supervisors
                    WHERE (tenant_id, environment, run_id, principal_id) = (%s,%s,%s,%s)""", principal,
            ).fetchone()
            if not allowed:
                raise approval_error(403, "This identity cannot delegate an incident.")
            proposal = _proposal_view(cursor, session, action_id)
            key = (*principal, body.operation_id)
            cursor.execute(
                """INSERT INTO enterpriseops_workflow.incident_delegations
                   (tenant_id, environment, run_id, principal_id, operation_id, action_id, fingerprint)
                   VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""", (*key, action_id, proposal.fingerprint),
            )
            row = cursor.execute(
                """SELECT child_id, action_id, fingerprint FROM enterpriseops_workflow.incident_delegations
                    WHERE (tenant_id, environment, run_id, principal_id, operation_id) = (%s,%s,%s,%s,%s)""", key,
            ).fetchone()
            if not row or row[1:] != (action_id, proposal.fingerprint):
                raise approval_error(409, "The operation is bound to another proposal.")
        response.headers["Cache-Control"] = "no-store"
        return IncidentDelegation(child_id=row[0], operation_id=body.operation_id, run_id=run_id,
                                  action_id=action_id, fingerprint=proposal.fingerprint)

    @router.get("/v1/approval-runs/{run_id}/incident-delegations/{child_id}")
    def recover(run_id: UUID, child_id: UUID, credentials: Credential, response: Response) -> IncidentDelegation:
        with _session(dsn, run_id, credentials) as (cursor, session):
            row = cursor.execute(
                """SELECT d.operation_id, d.action_id, d.fingerprint
                     FROM enterpriseops_workflow.incident_delegations d
                     JOIN enterpriseops_workflow.incident_supervisors s
                       USING (tenant_id, environment, run_id, principal_id)
                    WHERE (d.tenant_id,d.environment,d.run_id,d.principal_id,d.child_id) = (%s,%s,%s,%s,%s)""",
                (*session.scope.key, session.principal_id, child_id),
            ).fetchone()
            if not row:
                raise approval_error(404, "No current delegation for this identity.")
            operation_id, action_id, fingerprint = row
            if _proposal_view(cursor, session, action_id).fingerprint != fingerprint:
                raise approval_error(409, "The delegated proposal has changed.")
        response.headers["Cache-Control"] = "no-store"
        return IncidentDelegation(child_id=child_id, operation_id=operation_id, run_id=run_id,
                                  action_id=action_id, fingerprint=fingerprint)

    return router
