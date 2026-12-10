"""Resolve an investigation's current runbook from its authorized proposal."""
from collections.abc import Callable
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Response
from google.auth.exceptions import GoogleAuthError
from pydantic import BaseModel, ConfigDict, TypeAdapter

from .approval_api import Credential, _proposal_view, _session, approval_error
from .deployments import deployment_incident_ids
from .gcs_runbooks import (
    RunbookChanged, RunbookEvidence, RunbookMissing, RunbookReadError, RunbookSource, read_configured_runbook,
)
from .incident_deployments import IncidentId, ScopeLabel


class Binding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    tenant_id: ScopeLabel
    environment: ScopeLabel
    incident_id: IncidentId
    bucket: str
    object_name: str


Sources = dict[tuple[str, str, str], RunbookSource]
Reader = Callable[[RunbookSource], RunbookEvidence]


def configured_runbooks(raw: str | None) -> Sources:
    sources: Sources = {}
    if raw is not None:
        for item in TypeAdapter(list[Binding]).validate_json(raw):
            key = (item.tenant_id, item.environment, item.incident_id)
            if key in sources:
                raise ValueError("Duplicate incident runbook binding.")
            sources[key] = RunbookSource(item.bucket, item.object_name)
    return sources


class RunbookView(BaseModel):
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
        return RunbookView(incident_id=incident, origin=origin, evidence=evidence)

    return router
