"""Resolve an investigation's current runbook from its authorized proposal."""
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Response
from google.auth.exceptions import GoogleAuthError
from pydantic import BaseModel

from enterpriseops_api.approvals.approval_api import Credential, _proposal_view, _session, approval_error
from enterpriseops_api.simulation.deployments import deployment_incident_ids
from enterpriseops_api.integrations.gcs_runbooks import (
    RunbookChanged, RunbookEvidence, RunbookMissing, RunbookReadError, read_configured_runbook,
)


from enterpriseops_api.incidents.runbook_policy import Reader, Sources, runbook_reference


class RunbookView(BaseModel):
    proposal_fingerprint: str
    evidence_reference: str
    incident_id: str
    origin: Literal["gcs", "synthetic"]
    evidence: RunbookEvidence


def create_runbook_router(dsn: str, sources: Sources, reader: Reader = read_configured_runbook,
                          origin: Literal["gcs", "synthetic"] = "gcs") -> APIRouter:
    router = APIRouter()

    def resolve(run_id: UUID, action_id: UUID, credentials: Credential):
        with _session(dsn, run_id, credentials) as (cursor, session):
            proposal = _proposal_view(cursor, session, action_id)
            incidents = deployment_incident_ids(proposal.proposal.evidence_refs)
            if len(incidents) != 1:
                return None
            incident, = incidents
            source = sources.get((session.scope.tenant_id, session.scope.environment, incident))
            return (proposal.fingerprint, incident, source) if source else None

    @router.get("/v1/approval-runs/{run_id}/proposals/{action_id}/runbook", operation_id="readInvestigationRunbook")
    def get_runbook(run_id: UUID, action_id: UUID, credentials: Credential, response: Response) -> RunbookView | None:
        response.headers["Cache-Control"] = "no-store"
        binding = resolve(run_id, action_id, credentials)
        if binding is None:
            return None
        _, incident, source = binding
        try:
            evidence = reader(source)
        except RunbookMissing:
            raise approval_error(404, "The configured runbook is missing.") from None
        except RunbookChanged:
            raise approval_error(409, "The runbook changed during retrieval.") from None
        except (RunbookReadError, GoogleAuthError):
            raise approval_error(503, "The configured runbook is unavailable.") from None
        if resolve(run_id, action_id, credentials) != binding:
            raise approval_error(409, "The investigation changed during retrieval.")
        if (evidence.version.bucket, evidence.version.name) != (source.bucket, source.object_name):
            raise approval_error(503, "The returned runbook did not match its source.")
        return RunbookView(proposal_fingerprint=binding[0], evidence_reference=runbook_reference(evidence),
                           incident_id=incident, origin=origin, evidence=evidence)

    return router
