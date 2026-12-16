"""Project an investigation's activity from authorized workflow records."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Response
from psycopg import Cursor
from pydantic import AwareDatetime, BaseModel, Field, PositiveInt, ValidationError

from enterpriseops_api.approvals.approval_api import Credential, DeliveryView, ProposalView, _deployment_request, _proposal_view, _session, approval_error
from enterpriseops_api.simulation.deployments import ReleaseEvidenceFailure
from enterpriseops_api.integrations.incident_deployments import DeploymentSources
from enterpriseops_api.incidents.run_deployment_evidence import deployment_page, deployment_tasks
from enterpriseops_api.workflows.workflow_intake import RunScope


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
    events: Annotated[list[InvestigationEvent], Field(max_length=60)]
    older_attempts_omitted: bool = False


ROLLBACK_HISTORY_LIMIT = 10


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


def _rollback_events(cursor: Cursor, scope: RunScope, view: ProposalView) -> tuple[list[InvestigationEvent], bool]:
    # Each saved decision anchors one version, including versions replaced by a later proposal.
    rows = cursor.execute(
        """WITH attempts AS MATERIALIZED (
               SELECT tenant_id, environment, run_id, action_id, version, fingerprint, decision, decided_at, revoked_at,
                      proposal->>'rollback_release' AS release, (proposal->>'operation_id')::uuid AS operation_id
                 FROM enterpriseops_workflow.rollback_decisions
                WHERE (tenant_id, environment, run_id, action_id) = (%s, %s, %s, %s)
                  AND (version < %s OR (version, fingerprint) = (%s, %s))
                ORDER BY version DESC
                LIMIT %s
           )
           SELECT attempt.version, attempt.release, attempt.decision, attempt.decided_at, attempt.revoked_at,
                  receipt.executed_at, receipt.release, delivery.completed_at, delivery.result
             FROM attempts AS attempt
             LEFT JOIN enterpriseops_workflow.accepted_tasks AS task
               ON (task.tenant_id, task.environment, task.run_id, task.operation_id)
                = (attempt.tenant_id, attempt.environment, attempt.run_id, attempt.operation_id)
              AND attempt.decision = 'approved'
              AND task.request->>'kind' = 'execute_approved_rollback'
              AND task.request->>'fingerprint' = attempt.fingerprint
             LEFT JOIN enterpriseops_workflow.dispatch_outbox AS delivery
               ON (delivery.tenant_id, delivery.environment, delivery.run_id, delivery.task_id)
                = (task.tenant_id, task.environment, task.run_id, task.task_id)
             LEFT JOIN enterpriseops_workflow.rollback_receipts AS receipt
               ON (receipt.tenant_id, receipt.environment, receipt.run_id, receipt.operation_id)
                = (attempt.tenant_id, attempt.environment, attempt.run_id, attempt.operation_id)
              AND (receipt.action_id, receipt.version, receipt.fingerprint)
                = (attempt.action_id, attempt.version, attempt.fingerprint)
              AND attempt.decision = 'approved'
            ORDER BY attempt.version DESC""",
        (*scope.key, view.proposal.action_id, view.proposal.version, view.proposal.version, view.fingerprint,
         ROLLBACK_HISTORY_LIMIT + 1),
    ).fetchall()
    events = [event for row in reversed(rows[:ROLLBACK_HISTORY_LIMIT]) for event in _attempt_events(row)]
    return events, len(rows) > ROLLBACK_HISTORY_LIMIT


def _attempt_events(row) -> list[InvestigationEvent]:
    version, release, decision, decided_at, revoked_at, executed_at, applied_release, completed_at, result = row
    events: list[InvestigationEvent] = [
        RollbackEvent(id=f"{version}:decision", occurred_at=decided_at, kind=decision, version=version, release=release),
    ]
    if revoked_at:
        events.append(RollbackEvent(id=f"{version}:revoked", occurred_at=revoked_at, kind="approval_revoked",
                                    version=version, release=release))
    if executed_at:
        events.append(RollbackEvent(id=f"{version}:applied", occurred_at=executed_at, kind="rollback_applied",
                                    version=version, release=applied_release))
    if completed_at and result is not None:
        delivery = DeliveryView.model_validate(result)
        if delivery.outcome in ("verified", "verification_failed") and executed_at and delivery.verification:
            finished = "recovery_verified" if delivery.outcome == "verified" else "recovery_failed"
            events.append(RollbackEvent(id=f"{version}:verification", occurred_at=completed_at, kind=finished,
                                        version=version, release=delivery.verification.observed_release))
        elif delivery.outcome in ("blocked", "invalid_request"):
            finished = "rollback_blocked" if delivery.outcome == "blocked" else "rollback_invalid"
            events.append(RollbackEvent(id=f"{version}:execution_failed", occurred_at=completed_at, kind=finished,
                                        version=version, release=release, reason_code=delivery.reason_code))
    return events


def create_investigation_activity_router(dsn: str, sources: DeploymentSources) -> APIRouter:
    router = APIRouter()

    @router.get("/v1/approval-runs/{run_id}/proposals/{action_id}/activity", operation_id="readInvestigationActivity")
    def read_activity(run_id: UUID, action_id: UUID, credentials: Credential, response: Response) -> InvestigationActivity:
        with _session(dsn, run_id, credentials) as (cursor, session):
            view = _proposal_view(cursor, session, action_id)
            try:
                attempts, older_attempts_omitted = _rollback_events(cursor, session.scope, view)
                events = _collection_events(cursor, session.scope, view, sources) + attempts
                events.sort(key=lambda event: event.occurred_at)
                activity = InvestigationActivity(
                    proposal_version=view.proposal.version, events=events, older_attempts_omitted=older_attempts_omitted,
                )
            except ValidationError:
                raise approval_error(503, "The recorded investigation activity is unavailable.") from None
        response.headers["Cache-Control"] = "no-store"
        return activity

    return router
