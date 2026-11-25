"""Expose proposal review for a session bound to one simulator run."""

from contextlib import contextmanager
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
import json
import re
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Response, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
import psycopg
from psycopg import Cursor
from psycopg.rows import tuple_row
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .simulator import Decision, RollbackForbidden, RollbackProposal, RollbackRejected, Version, record_rollback_decision
from .workflow_intake import RunScope, bind_run_scope, workflow_transaction


Credential = Annotated[HTTPAuthorizationCredentials | None, Security(HTTPBearer(auto_error=False))]
Fingerprint = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class ApprovalInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    version: Version
    fingerprint: Fingerprint
    decision: Decision


class RecordedDecision(BaseModel):
    decision: Decision
    decided_at: datetime
    revoked_at: datetime | None


class ProposalView(BaseModel):
    proposal: RollbackProposal
    fingerprint: Fingerprint
    decision: RecordedDecision | None


@dataclass(frozen=True)
class ApprovalSession:
    scope: RunScope
    principal_id: UUID
    expires_at: datetime


def _error(status: int, detail: str) -> HTTPException:
    headers = {"Cache-Control": "no-store"}
    if status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    return HTTPException(status, detail, headers=headers)


@contextmanager
def _session(
    dsn: str, run_id: UUID, credentials: HTTPAuthorizationCredentials | None,
) -> Iterator[tuple[Cursor, ApprovalSession]]:
    if credentials is None or not re.fullmatch(r"[A-Za-z0-9_-]{43}", credentials.credentials):
        raise _error(401, "A valid run session is required.")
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
                    raise _error(401, "A valid run session is required.")
                tenant, environment, principal_id, expires_at = record
                session = ApprovalSession(RunScope(tenant, environment, run_id), principal_id, expires_at)
                bind_run_scope(connection, session.scope)
                yield cursor, session
                cursor.execute("SELECT %s > statement_timestamp()", (session.expires_at,))
                active, = cursor.fetchone()
                if not active:
                    raise _error(401, "A valid run session is required.")
    except psycopg.Error:
        raise _error(503, "The approval store is unavailable.") from None


def _proposal_view(cursor: Cursor, scope: RunScope, action_id: UUID) -> ProposalView:
    cursor.execute(
        """SELECT proposal.proposal, proposal.fingerprint, decision.decision, decision.decided_at, decision.revoked_at
             FROM enterpriseops_workflow.rollback_proposals AS proposal
             LEFT JOIN enterpriseops_workflow.rollback_decisions AS decision
               ON (decision.tenant_id, decision.environment, decision.run_id, decision.action_id, decision.version)
                   = (proposal.tenant_id, proposal.environment, proposal.run_id, proposal.action_id, proposal.version)
              AND decision.fingerprint = proposal.fingerprint
            WHERE (proposal.tenant_id, proposal.environment, proposal.run_id, proposal.action_id)
                  = (%s, %s, %s, %s)""",
        (*scope.key, action_id),
    )
    record = cursor.fetchone()
    if record is None:
        raise _error(404, "No proposal exists in this run.")
    snapshot, fingerprint, decision, decided_at, revoked_at = record
    try:
        draft = {key: snapshot[key] for key in RollbackProposal.model_fields}
        return ProposalView(
            proposal=RollbackProposal.model_validate_json(json.dumps(draft)),
            fingerprint=fingerprint,
            decision=RecordedDecision(decision=decision, decided_at=decided_at, revoked_at=revoked_at)
            if decision is not None else None,
        )
    except (KeyError, ValidationError):
        raise _error(503, "The stored proposal is unavailable.") from None


def create_approval_router(dsn: str) -> APIRouter:
    router = APIRouter(prefix="/v1/approval-runs/{run_id}/proposals/{action_id}")

    @router.get("", operation_id="readRollbackProposal")
    def read_proposal(run_id: UUID, action_id: UUID, credentials: Credential, response: Response) -> ProposalView:
        with _session(dsn, run_id, credentials) as (cursor, session):
            view = _proposal_view(cursor, session.scope, action_id)
        response.headers["Cache-Control"] = "no-store"
        return view

    @router.post("/decision", operation_id="recordRollbackDecision")
    def record_decision(
        run_id: UUID, action_id: UUID, body: ApprovalInput, credentials: Credential, response: Response,
    ) -> RecordedDecision:
        with _session(dsn, run_id, credentials) as (cursor, session):
            view = _proposal_view(cursor, session.scope, action_id)
            if (body.version, body.fingerprint) != (view.proposal.version, view.fingerprint):
                raise _error(409, "The proposal changed. Read it again before deciding.")
            try:
                decided_at, revoked_at = record_rollback_decision(
                    cursor, session.scope, session.principal_id, view.proposal, body.decision,
                    session_expires_at=session.expires_at,
                )
            except RollbackForbidden:
                raise _error(403, "This session cannot decide approvals in this run.") from None
            except RollbackRejected:
                raise _error(409, "The decision could not be recorded for this proposal.") from None
        response.headers["Cache-Control"] = "no-store"
        return RecordedDecision(decision=body.decision, decided_at=decided_at, revoked_at=revoked_at)

    return router
