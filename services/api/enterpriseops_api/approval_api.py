"""Expose proposal review for a session bound to one simulator run."""

from contextlib import contextmanager
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
import json
import re
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Response, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
import psycopg
from psycopg import Cursor
from psycopg.rows import tuple_row
from pydantic import BaseModel, ConfigDict, ValidationError

from .simulator import (
    Decision, Fingerprint, RollbackDelivery, RollbackForbidden, RollbackProposal, RollbackRejected,
    Version, record_rollback_decision,
)
from .workflow_intake import OperationConflict, RunScope, bind_run_scope, enqueue_task, workflow_transaction


Credential = Annotated[HTTPAuthorizationCredentials | None, Security(HTTPBearer(auto_error=False))]


class ApprovalInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    version: Version
    fingerprint: Fingerprint
    decision: Decision


class RecordedDecision(BaseModel):
    decision: Decision
    decided_at: datetime
    revoked_at: datetime | None
    task_id: UUID | None = None


class VerificationView(BaseModel):
    model_config = ConfigDict(strict=True)

    observed_release: str
    observed_revision: int
    healthy: bool


class DeliveryView(BaseModel):
    outcome: Literal["queued", "processing", "verified", "verification_failed", "blocked", "invalid_request"]
    verification: VerificationView | None = None


class ProposalView(BaseModel):
    tenant_id: str
    environment: str
    proposal: RollbackProposal
    fingerprint: Fingerprint
    can_decide: bool
    decision: RecordedDecision | None
    delivery: DeliveryView | None


@dataclass(frozen=True)
class ApprovalSession:
    scope: RunScope
    principal_id: UUID
    expires_at: datetime


def approval_error(status: int, detail: str) -> HTTPException:
    headers = {"Cache-Control": "no-store"}
    if status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    return HTTPException(status, detail, headers=headers)


@contextmanager
def _session(
    dsn: str, run_id: UUID, credentials: HTTPAuthorizationCredentials | None,
) -> Iterator[tuple[Cursor, ApprovalSession]]:
    if credentials is None or not re.fullmatch(r"[A-Za-z0-9_-]{43}", credentials.credentials):
        raise approval_error(401, "A valid run session is required.")
    digest = sha256(credentials.credentials.encode()).digest()
    try:
        with psycopg.connect(dsn, connect_timeout=5) as connection, workflow_transaction(connection):
            connection.execute("SET LOCAL statement_timeout = '5s'")
            with connection.cursor(row_factory=tuple_row) as cursor:
                cursor.execute(
                    "SELECT * FROM enterpriseops_workflow.resolve_approval_session(%s, %s)", (digest, run_id),
                )
                record = cursor.fetchone()
                if record is None:
                    raise approval_error(401, "A valid run session is required.")
                tenant, environment, principal_id, expires_at = record
                session = ApprovalSession(RunScope(tenant, environment, run_id), principal_id, expires_at)
                bind_run_scope(connection, session.scope)
                yield cursor, session
                cursor.execute("SELECT %s > statement_timestamp()", (session.expires_at,))
                active, = cursor.fetchone()
                if not active:
                    raise approval_error(401, "A valid run session is required.")
    except psycopg.Error:
        raise approval_error(503, "The approval store is unavailable.") from None


def _proposal_view(cursor: Cursor, session: ApprovalSession, action_id: UUID) -> ProposalView:
    scope = session.scope
    cursor.execute(
        """SELECT proposal.proposal, proposal.fingerprint, decision.decision,
                  decision.decided_at, decision.revoked_at, task.task_id, delivery.result,
                  COALESCE(delivery.lease_expires_at > statement_timestamp(), false),
                  enterpriseops_workflow.lock_simulator_permission(%s, 'approve')
             FROM enterpriseops_workflow.rollback_proposals AS proposal
             LEFT JOIN enterpriseops_workflow.rollback_decisions AS decision
               ON (decision.tenant_id, decision.environment, decision.run_id, decision.action_id, decision.version)
                   = (proposal.tenant_id, proposal.environment, proposal.run_id, proposal.action_id, proposal.version)
              AND decision.fingerprint = proposal.fingerprint
             LEFT JOIN enterpriseops_workflow.accepted_tasks AS task
               ON (task.tenant_id, task.environment, task.run_id, task.operation_id)
                   = (decision.tenant_id, decision.environment, decision.run_id,
                      (decision.proposal->>'operation_id')::uuid)
              AND decision.decision = 'approved'
              AND task.request->>'kind' = 'execute_approved_rollback'
              AND task.request->>'fingerprint' = decision.fingerprint
             LEFT JOIN enterpriseops_workflow.dispatch_outbox AS delivery
               ON (delivery.tenant_id, delivery.environment, delivery.run_id, delivery.task_id)
                   = (task.tenant_id, task.environment, task.run_id, task.task_id)
            WHERE (proposal.tenant_id, proposal.environment, proposal.run_id, proposal.action_id)
                  = (%s, %s, %s, %s)""",
        (session.principal_id, *scope.key, action_id),
    )
    record = cursor.fetchone()
    if record is None:
        raise approval_error(404, "No proposal exists in this run.")
    snapshot, fingerprint, decision, decided_at, revoked_at, task_id, result, processing, can_decide = record
    try:
        draft = {key: snapshot[key] for key in RollbackProposal.model_fields}
        delivery = None
        if result is not None:
            delivery = DeliveryView.model_validate(result)
            if delivery.outcome in {"verified", "verification_failed"} and delivery.verification is None:
                raise approval_error(503, "The stored verification is unavailable.")
        elif task_id is not None:
            delivery = DeliveryView(outcome="processing" if processing else "queued")
        return ProposalView(
            tenant_id=scope.tenant_id,
            environment=scope.environment,
            proposal=RollbackProposal.model_validate_json(json.dumps(draft)),
            fingerprint=fingerprint,
            can_decide=can_decide,
            decision=RecordedDecision(decision=decision, decided_at=decided_at, revoked_at=revoked_at, task_id=task_id)
            if decision is not None else None,
            delivery=delivery,
        )
    except (KeyError, ValidationError):
        raise approval_error(503, "The stored proposal is unavailable.") from None


def create_approval_router(dsn: str) -> APIRouter:
    router = APIRouter(prefix="/v1/approval-runs/{run_id}/proposals/{action_id}")

    @router.get("", operation_id="readRollbackProposal")
    def read_proposal(run_id: UUID, action_id: UUID, credentials: Credential, response: Response) -> ProposalView:
        with _session(dsn, run_id, credentials) as (cursor, session):
            view = _proposal_view(cursor, session, action_id)
        response.headers["Cache-Control"] = "no-store"
        return view

    @router.post("/decision", operation_id="recordRollbackDecision")
    def record_decision(
        run_id: UUID, action_id: UUID, body: ApprovalInput, credentials: Credential, response: Response,
    ) -> RecordedDecision:
        with _session(dsn, run_id, credentials) as (cursor, session):
            view = _proposal_view(cursor, session, action_id)
            if (body.version, body.fingerprint) != (view.proposal.version, view.fingerprint):
                raise approval_error(409, "The proposal changed. Read it again before deciding.")
            try:
                decided_at, revoked_at, created = record_rollback_decision(
                    cursor, session.scope, session.principal_id, view.proposal, body.decision,
                    session_expires_at=session.expires_at,
                )
            except RollbackForbidden:
                raise approval_error(403, "This session cannot decide approvals in this run.") from None
            except RollbackRejected:
                raise approval_error(409, "The decision could not be recorded for this proposal.") from None

            task_id = None
            if body.decision == "approved":
                cursor.execute("SELECT %s > statement_timestamp()", (view.proposal.expires_at,))
                active, = cursor.fetchone()
                if revoked_at is None and (created or active):
                    delivery = RollbackDelivery(
                        schema_version=1, kind="execute_approved_rollback",
                        proposal=view.proposal, fingerprint=view.fingerprint,
                    )
                    try:
                        task = enqueue_task(
                            cursor, session.scope, view.proposal.operation_id, delivery.model_dump(mode="json"),
                        )
                    except OperationConflict:
                        raise approval_error(409, "The rollback operation ID is already in use.") from None
                    task_id = task.task_id
                else:
                    existing = _proposal_view(cursor, session, action_id).decision
                    if existing is not None:
                        task_id = existing.task_id
        response.headers["Cache-Control"] = "no-store"
        return RecordedDecision(
            decision=body.decision, decided_at=decided_at, revoked_at=revoked_at, task_id=task_id,
        )

    return router
