"""Project an investigation's activity from authorized workflow records."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Response
from psycopg import Cursor
from pydantic import AwareDatetime, BaseModel, Field, PositiveInt, ValidationError

from .approval_api import Credential, DeliveryView, ProposalView, _deployment_request, _proposal_view, _session, approval_error
from .deployments import ReleaseEvidenceFailure
from .incident_deployments import DeploymentSources
from .run_deployment_evidence import deployment_page, deployment_tasks
from .workflow_intake import RunScope


class ActivityEvent(BaseModel):
    id: str
    occurred_at: AwareDatetime


class CollectionEvent(ActivityEvent):
    kind: Literal["collection_requested", "deployments_collected", "no_deployments", "collection_rate_limited",
                  "collection_unavailable", "collection_invalid"]
    page: PositiveInt


class RollbackEvent(ActivityEvent):
    kind: Literal["approved", "rejected", "approval_revoked", "rollback_applied", "rollback_blocked",
                  "rollback_invalid", "recovery_verified", "recovery_failed"]
    version: PositiveInt
    release: str
    reason_code: ReleaseEvidenceFailure | None = Field(default=None, exclude_if=lambda value: value is None)


InvestigationEvent = CollectionEvent | RollbackEvent


class InvestigationActivity(BaseModel):
    proposal_version: PositiveInt
    events: Annotated[list[InvestigationEvent], Field(max_length=24)]


collection_completions = {
    "found": "deployments_collected", "not_found": "no_deployments", "rate_limited": "collection_rate_limited",
    "source_unavailable": "collection_unavailable", "invalid_request": "collection_invalid",
}


def _collection_events(
    cursor: Cursor, scope: RunScope, view: ProposalView, sources: DeploymentSources,
) -> list[InvestigationEvent]:
    request = _deployment_request(view, sources)
    if request is None:
        return []
    events: list[InvestigationEvent] = []
    for row in reversed(deployment_tasks(cursor, scope, sources, incident_id=request.incident_id, limit=10)):
        task_id, accepted_at, *_ = row
        page = deployment_page(row)
        events.append(CollectionEvent(id=f"{task_id}:requested", occurred_at=accepted_at,
                                      kind="collection_requested", page=page.page))
        completion = collection_completions.get(page.outcome)
        if completion and page.collected_at:
            events.append(CollectionEvent(id=f"{task_id}:completed", occurred_at=page.collected_at,
                                          kind=completion, page=page.page))
    return events


def _rollback_events(cursor: Cursor, scope: RunScope, view: ProposalView) -> list[InvestigationEvent]:
    decision, proposal = view.decision, view.proposal
    if decision is None:
        return []
    version, release = proposal.version, proposal.rollback_release
    events: list[InvestigationEvent] = [
        RollbackEvent(id="decision", occurred_at=decision.decided_at, kind=decision.decision, version=version, release=release),
    ]
    if decision.revoked_at:
        events.append(RollbackEvent(id="revoked", occurred_at=decision.revoked_at, kind="approval_revoked",
                                    version=version, release=release))
    if decision.decision != "approved":
        return events

    # Read the effect receipt and the saved worker result in the same snapshot.
    executed_at, applied_release, completed_at, result = cursor.execute(
        """SELECT receipt.executed_at, receipt.release, delivery.completed_at, delivery.result
             FROM (VALUES (%s::text, %s::text, %s::uuid)) AS scope(tenant_id, environment, run_id)
             LEFT JOIN enterpriseops_workflow.rollback_receipts AS receipt
               ON (receipt.tenant_id, receipt.environment, receipt.run_id)
                = (scope.tenant_id, scope.environment, scope.run_id)
              AND (receipt.operation_id, receipt.action_id, receipt.version, receipt.fingerprint) = (%s, %s, %s, %s)
             LEFT JOIN enterpriseops_workflow.dispatch_outbox AS delivery
               ON (delivery.tenant_id, delivery.environment, delivery.run_id, delivery.task_id)
                = (scope.tenant_id, scope.environment, scope.run_id, %s)""",
        (*scope.key, proposal.operation_id, proposal.action_id, version, view.fingerprint, decision.task_id),
    ).fetchone()
    if executed_at:
        events.append(RollbackEvent(id="applied", occurred_at=executed_at, kind="rollback_applied",
                                    version=version, release=applied_release))
    if completed_at and result is not None:
        delivery = DeliveryView.model_validate(result)
        if delivery.outcome in ("verified", "verification_failed") and executed_at and delivery.verification:
            finished = "recovery_verified" if delivery.outcome == "verified" else "recovery_failed"
            events.append(RollbackEvent(id="verification", occurred_at=completed_at, kind=finished,
                                        version=version, release=delivery.verification.observed_release))
        elif delivery.outcome in ("blocked", "invalid_request"):
            finished = "rollback_blocked" if delivery.outcome == "blocked" else "rollback_invalid"
            events.append(RollbackEvent(id="execution_failed", occurred_at=completed_at, kind=finished,
                                        version=version, release=release, reason_code=delivery.reason_code))
    return events


def create_investigation_activity_router(dsn: str, sources: DeploymentSources) -> APIRouter:
    router = APIRouter()

    @router.get("/v1/approval-runs/{run_id}/proposals/{action_id}/activity", operation_id="readInvestigationActivity")
    def read_activity(run_id: UUID, action_id: UUID, credentials: Credential, response: Response) -> InvestigationActivity:
        with _session(dsn, run_id, credentials) as (cursor, session):
            view = _proposal_view(cursor, session, action_id)
            try:
                events = _collection_events(cursor, session.scope, view, sources) + _rollback_events(cursor, session.scope, view)
                events.sort(key=lambda event: event.occurred_at)
                activity = InvestigationActivity(proposal_version=view.proposal.version, events=events)
            except ValidationError:
                raise approval_error(503, "The recorded investigation activity is unavailable.") from None
        response.headers["Cache-Control"] = "no-store"
        return activity

    return router
