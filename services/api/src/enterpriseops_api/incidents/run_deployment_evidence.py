"""Expose saved GitHub deployment evidence through a scoped review session."""

import json
from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Response
from psycopg import Cursor
from psycopg.types.json import Jsonb
from pydantic import AwareDatetime, BaseModel, Field, PositiveInt

from enterpriseops_api.approvals.approval_api import Credential, _deployment_request, _proposal_view, _session, approval_error
from enterpriseops_api.integrations.github_deployments import DeploymentPage
from enterpriseops_api.integrations.incident_deployments import INCIDENT_READ, DeploymentSources, IncidentDeploymentRead
from enterpriseops_api.workflows.workflow_intake import RunScope


class DeploymentEvidenceRecord(BaseModel):
    id: str
    sha: str
    updated_at: AwareDatetime


DeploymentOutcome = Literal["queued", "processing", "found", "not_found", "rate_limited", "source_unavailable", "invalid_request"]


class RunDeploymentEvidence(BaseModel):
    incident_id: str
    repository: str
    github_environment: str
    page: PositiveInt
    outcome: DeploymentOutcome
    collected_at: AwareDatetime | None = None
    records: list[DeploymentEvidenceRecord] = Field(default_factory=list)
    next_page: PositiveInt | None = None


DeploymentTaskRow = tuple[UUID, datetime, dict, dict | None, datetime | None, bool]


def deployment_tasks(
    cursor: Cursor, scope: RunScope, sources: DeploymentSources, *, incident_id: str | None = None, limit: int = 1,
) -> list[DeploymentTaskRow]:
    authorized = [
        {"incident_id": incident, "repository": source.repository, "environment": source.environment}
        for (tenant, environment, incident), source in sources.items()
        if (tenant, environment) == (scope.tenant_id, scope.environment)
        and incident_id in (None, incident)
    ]
    if not authorized:
        return []
    return cursor.execute(
        """SELECT task.task_id, task.accepted_at, task.request, delivery.result, delivery.completed_at,
                  COALESCE(delivery.lease_expires_at > statement_timestamp(), false)
             FROM enterpriseops_workflow.accepted_tasks AS task
             JOIN enterpriseops_workflow.dispatch_outbox AS delivery
                USING (tenant_id, environment, run_id, task_id)
             JOIN jsonb_to_recordset(%s) AS allowed(incident_id text, repository text, environment text)
                ON task.request->>'incident_id' = allowed.incident_id
               AND task.request->>'repository' = allowed.repository
               AND task.request->>'github_environment' = allowed.environment
            WHERE (task.tenant_id, task.environment, task.run_id) = (%s, %s, %s)
              AND task.request->>'kind' = %s
            ORDER BY task.accepted_at DESC, task.task_id DESC
            LIMIT %s""",
        (Jsonb(authorized), *scope.key, INCIDENT_READ, limit),
    ).fetchall()


def deployment_page(row: DeploymentTaskRow) -> RunDeploymentEvidence:
    _, _, queued, result, completed_at, processing = row
    try:
        request = IncidentDeploymentRead.model_validate(queued)
        outcome = result["outcome"] if result is not None else ("processing" if processing else "queued")
        records = []
        next_page = None
        if outcome in {"found", "not_found"}:
            deployments = DeploymentPage.model_validate_json(json.dumps(result["deployments"]))
            if (
                (deployments.repository, deployments.environment) != (request.repository, request.github_environment)
                or (result.get("source"), result.get("incident_id"), result.get("page"))
                    != ("github", request.incident_id, request.page)
                or any(record.environment != request.github_environment for record in deployments.records)
                or len(deployments.records) > 20 or bool(deployments.records) != (outcome == "found")
            ):
                raise ValueError
            records = [DeploymentEvidenceRecord(id=str(record.id), sha=record.sha, updated_at=record.updated_at)
                       for record in deployments.records]
            next_page = deployments.next_page
        return RunDeploymentEvidence(
            incident_id=request.incident_id, repository=request.repository, github_environment=request.github_environment,
            page=request.page, outcome=outcome, collected_at=completed_at, records=records, next_page=next_page,
        )
    except (KeyError, TypeError, ValueError):
        raise approval_error(503, "The stored deployment evidence is unavailable.") from None


def _latest_page(
    cursor: Cursor, scope: RunScope, sources: DeploymentSources, *, incident_id: str | None = None,
) -> RunDeploymentEvidence | None:
    rows = deployment_tasks(cursor, scope, sources, incident_id=incident_id)
    return deployment_page(rows[0]) if rows else None


def create_run_deployment_router(dsn: str, sources: DeploymentSources) -> APIRouter:
    router = APIRouter()

    @router.get("/v1/approval-runs/{run_id}/deployment-evidence", operation_id="readRunDeploymentEvidence")
    def read_evidence(run_id: UUID, credentials: Credential, response: Response) -> RunDeploymentEvidence | None:
        with _session(dsn, run_id, credentials) as (cursor, session):
            evidence = _latest_page(cursor, session.scope, sources)
        response.headers["Cache-Control"] = "no-store"
        return evidence

    @router.get("/v1/approval-runs/{run_id}/proposals/{action_id}/deployment-evidence",
                operation_id="readInvestigationDeploymentEvidence")
    def read_investigation_evidence(
        run_id: UUID, action_id: UUID, credentials: Credential, response: Response,
    ) -> RunDeploymentEvidence | None:
        with _session(dsn, run_id, credentials) as (cursor, session):
            proposal = _proposal_view(cursor, session, action_id)
            request = _deployment_request(proposal, sources)
            evidence = _latest_page(cursor, session.scope, sources, incident_id=request.incident_id) if request else None
        response.headers["Cache-Control"] = "no-store"
        return evidence

    return router
