"""Record an exact rollback decision and execute it within a scoped simulator run."""

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from psycopg import Connection, Cursor
from psycopg.rows import tuple_row
from psycopg.types.json import Jsonb
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, model_validator

from enterpriseops_api.simulation.deployments import ReleaseEvidenceFailure, ReleaseEvidenceUnavailable, read_bound_release
from enterpriseops_api.incidents.runbook_policy import RunbookPolicy
from enterpriseops_api.workflows.workflow_intake import RunScope, TaskLease, require_current_lease, scoped_transaction


class RollbackRejected(ValueError):
    """The current scope, decision, or simulator state does not permit the operation."""

    def __init__(self, message: str, *, reason_code: ReleaseEvidenceFailure | None = None):
        super().__init__(message)
        self.reason_code = reason_code


class RollbackForbidden(RollbackRejected):
    """The caller lacks a required run permission."""


Version = Annotated[int, Field(gt=0, le=2**63 - 1)]
Release = Annotated[str, Field(min_length=1, max_length=128)]
EvidenceRef = Annotated[str, Field(min_length=1)]
Fingerprint = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Decision = Literal["approved", "rejected"]


class RollbackProposal(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    action_id: UUID
    version: Version
    operation_id: UUID
    service_id: Annotated[str, Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=63)]
    expected_revision: Version
    expected_release: Release
    rollback_release: Release
    evidence_refs: Annotated[tuple[EvidenceRef, ...], Field(min_length=1)]
    expires_at: AwareDatetime

    @model_validator(mode="after")
    def validate_target(self):
        if self.expected_release == self.rollback_release:
            raise ValueError("The rollback must target a different release.")
        return self


class RollbackDelivery(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    schema_version: Annotated[int, Field(ge=1, le=1)]
    kind: Literal["execute_approved_rollback"]
    proposal: RollbackProposal
    fingerprint: Fingerprint


@dataclass(frozen=True)
class RollbackReceipt:
    operation_id: UUID
    previous_release: str
    release: str
    revision: int
    executed_at: datetime


@dataclass(frozen=True)
class RollbackVerification:
    verified: bool
    observed_release: str
    observed_revision: int
    healthy: bool


def _snapshot(scope: RunScope, proposal: RollbackProposal) -> dict[str, JsonValue]:
    return {
        "tenant_id": scope.tenant_id,
        "environment": scope.environment,
        "run_id": str(scope.run_id),
        "schema_version": 1,
        "tool": "rollback_deployment",
        **proposal.model_dump(mode="json", exclude={"expires_at"}),
        "expires_at": proposal.expires_at.astimezone(timezone.utc).isoformat(),
    }


def _fingerprint(snapshot: dict[str, JsonValue]) -> str:
    return sha256(json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _require_permission(cursor: Cursor, principal_id: UUID, permission: str) -> None:
    cursor.execute("SELECT enterpriseops_workflow.lock_simulator_permission(%s, %s)", (principal_id, permission))
    allowed, = cursor.fetchone()
    if not allowed:
        raise RollbackForbidden(f"This principal lacks {permission} permission in this run.")


def _lock_proposal(cursor: Cursor, action_id: UUID) -> tuple[int, str] | None:
    cursor.execute("SELECT * FROM enterpriseops_workflow.lock_rollback_proposal(%s)", (action_id,))
    return cursor.fetchone()


def _require_current(current: tuple[int, str] | None, proposal: RollbackProposal, fingerprint: str) -> None:
    if current != (proposal.version, fingerprint):
        raise RollbackRejected("The request does not match the current rollback proposal.")


def publish_rollback(connection: Connection, scope: RunScope, proposer_id: UUID, proposal: RollbackProposal) -> str:
    with scoped_transaction(connection, scope), connection.cursor(row_factory=tuple_row) as cursor:
        return record_rollback_proposal(cursor, scope, proposer_id, proposal)


def record_rollback_proposal(cursor: Cursor, scope: RunScope, proposer_id: UUID, proposal: RollbackProposal) -> str:
    _require_permission(cursor, proposer_id, "propose")
    snapshot = _snapshot(scope, proposal)
    fingerprint = _fingerprint(snapshot)
    cursor.execute(
        """INSERT INTO enterpriseops_workflow.rollback_proposals AS current
                       (tenant_id, environment, run_id, action_id, version, fingerprint, proposal)
               VALUES (%s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (tenant_id, environment, run_id, action_id) DO UPDATE
                  SET version = EXCLUDED.version, fingerprint = EXCLUDED.fingerprint, proposal = EXCLUDED.proposal
                WHERE current.version < EXCLUDED.version
               RETURNING version""",
        (*scope.key, proposal.action_id, proposal.version, fingerprint, Jsonb(snapshot)),
    )
    if cursor.fetchone() is None:
        _require_current(_lock_proposal(cursor, proposal.action_id), proposal, fingerprint)
    return fingerprint


def decide_rollback(
    connection: Connection,
    scope: RunScope,
    approver_id: UUID,
    proposal: RollbackProposal,
    decision: Decision,
) -> None:
    with scoped_transaction(connection, scope), connection.cursor(row_factory=tuple_row) as cursor:
        record_rollback_decision(cursor, scope, approver_id, proposal, decision)


def record_rollback_decision(
    cursor: Cursor,
    scope: RunScope,
    approver_id: UUID,
    proposal: RollbackProposal,
    decision: Decision,
    *,
    session_expires_at: datetime | None = None,
) -> tuple[datetime, datetime | None, bool]:
    """Record a decision within the caller's authenticated, run-scoped transaction."""
    snapshot = _snapshot(scope, proposal)
    fingerprint = _fingerprint(snapshot)
    expires_at = min(proposal.expires_at, session_expires_at) if session_expires_at else proposal.expires_at
    _require_permission(cursor, approver_id, "approve")
    _require_current(_lock_proposal(cursor, proposal.action_id), proposal, fingerprint)
    key = (*scope.key, proposal.action_id, proposal.version)
    cursor.execute(
        """INSERT INTO enterpriseops_workflow.rollback_decisions
                   (tenant_id, environment, run_id, action_id, version, fingerprint, proposal, approver_id, decision)
           SELECT %s, %s, %s, %s, %s, %s, %s, %s, %s
            WHERE %s > statement_timestamp()
           ON CONFLICT (tenant_id, environment, run_id, action_id, version) DO NOTHING
           RETURNING decided_at, revoked_at""",
        (*key, fingerprint, Jsonb(snapshot), approver_id, decision, expires_at),
    )
    inserted = cursor.fetchone()
    if inserted is not None:
        return (*inserted, True)

    cursor.execute(
        """SELECT decided_at, revoked_at FROM enterpriseops_workflow.rollback_decisions
            WHERE (tenant_id, environment, run_id, action_id, version) = (%s, %s, %s, %s, %s)
              AND approver_id = %s AND decision = %s AND fingerprint = %s
              AND COALESCE(%s::timestamptz, 'infinity') > statement_timestamp()""",
        (*key, approver_id, decision, fingerprint, session_expires_at),
    )
    recorded = cursor.fetchone()
    if recorded is None:
        raise RollbackRejected("This proposal already has a different decision or the request has expired.")
    return (*recorded, False)


def revoke_rollback(connection: Connection, scope: RunScope, approver_id: UUID, proposal: RollbackProposal) -> None:
    fingerprint = _fingerprint(_snapshot(scope, proposal))
    with scoped_transaction(connection, scope), connection.cursor(row_factory=tuple_row) as cursor:
        _require_permission(cursor, approver_id, "approve")
        _require_current(_lock_proposal(cursor, proposal.action_id), proposal, fingerprint)
        cursor.execute(
            """UPDATE enterpriseops_workflow.rollback_decisions
                  SET revoked_at = COALESCE(revoked_at, statement_timestamp())
                WHERE (tenant_id, environment, run_id, action_id, version) = (%s, %s, %s, %s, %s)
                  AND decision = 'approved' AND approver_id = %s
                RETURNING version""",
            (*scope.key, proposal.action_id, proposal.version, approver_id),
        )
        if cursor.fetchone() is None:
            raise RollbackRejected("No matching approval is available to revoke.")


def _find_receipt(
    cursor: Cursor, scope: RunScope, operation_id: UUID, fingerprint: str,
) -> RollbackReceipt | None:
    cursor.execute(
        """SELECT fingerprint, previous_release, release, revision, executed_at
             FROM enterpriseops_workflow.rollback_receipts
            WHERE (tenant_id, environment, run_id, operation_id) = (%s, %s, %s, %s)""",
        (*scope.key, operation_id),
    )
    record = cursor.fetchone()
    if record is None:
        return None
    original, *receipt = record
    if original != fingerprint:
        raise RollbackRejected("The operation ID belongs to a different rollback.")
    return RollbackReceipt(operation_id, *receipt)


def execute_rollback(
    connection: Connection, scope: RunScope, executor_id: UUID, proposal: RollbackProposal,
    *, evidence_database: Path | None = None, runbooks: RunbookPolicy | None = None,
) -> RollbackReceipt:
    fingerprint = _fingerprint(_snapshot(scope, proposal))
    with scoped_transaction(connection, scope), connection.cursor(row_factory=tuple_row) as cursor:
        return _execute_rollback(cursor, scope, executor_id, proposal, fingerprint, evidence_database, runbooks)


def execute_queued_rollback(
    connection: Connection, scope: RunScope, executor_id: UUID, lease: TaskLease,
    *, evidence_database: Path | None = None, runbooks: RunbookPolicy | None = None,
) -> tuple[RollbackReceipt, RollbackProposal]:
    delivery = RollbackDelivery.model_validate_json(json.dumps(lease.request))
    proposal = delivery.proposal
    if delivery.fingerprint != _fingerprint(_snapshot(scope, proposal)):
        raise RollbackRejected("The delivery does not match the reviewed rollback.")
    with scoped_transaction(connection, scope), connection.cursor(row_factory=tuple_row) as cursor:
        require_current_lease(cursor, scope, lease, proposal.operation_id)
        receipt = _execute_rollback(cursor, scope, executor_id, proposal, delivery.fingerprint, evidence_database, runbooks)
        require_current_lease(cursor, scope, lease, proposal.operation_id)
        return receipt, proposal


def _execute_rollback(
    cursor: Cursor, scope: RunScope, executor_id: UUID, proposal: RollbackProposal, fingerprint: str,
    evidence_database: Path | None, runbooks: RunbookPolicy | None,
) -> RollbackReceipt:
    _require_permission(cursor, executor_id, "execute")
    current = _lock_proposal(cursor, proposal.action_id)
    receipt = _find_receipt(cursor, scope, proposal.operation_id, fingerprint)
    if receipt is not None:
        return receipt

    _require_current(current, proposal, fingerprint)
    cursor.execute(
        """SELECT approver_id FROM enterpriseops_workflow.rollback_decisions
            WHERE (tenant_id, environment, run_id, action_id, version) = (%s, %s, %s, %s, %s)
              AND fingerprint = %s AND decision = 'approved' AND revoked_at IS NULL""",
        (*scope.key, proposal.action_id, proposal.version, fingerprint),
    )
    approval = cursor.fetchone()
    if approval is None:
        raise RollbackRejected("An active approval for the exact rollback is required.")
    _require_permission(cursor, approval[0], "approve")

    target = (*scope.key, proposal.service_id)
    cursor.execute(
        """SELECT 1 FROM enterpriseops_workflow.simulator_deployments
            WHERE (tenant_id, environment, run_id, service_id) = (%s, %s, %s, %s)
            FOR NO KEY UPDATE""",
        target,
    )
    if cursor.fetchone() is None:
        raise RollbackRejected("The simulator target is unavailable in this run.")
    try:
        read_bound_release(evidence_database, scope.tenant_id, proposal)
    except ReleaseEvidenceUnavailable as error:
        raise RollbackRejected(str(error), reason_code=error.reason_code) from None
    (runbooks or RunbookPolicy({})).verify(scope, proposal.evidence_refs)
    cursor.execute(
        """UPDATE enterpriseops_workflow.simulator_deployments
              SET release = rollback_release, revision = revision + 1, healthy = rollback_healthy
            WHERE (tenant_id, environment, run_id, service_id) = (%s, %s, %s, %s)
              AND release = %s AND revision = %s AND rollback_release = %s
              AND %s > statement_timestamp()
            RETURNING release, revision""",
        (*target, proposal.expected_release, proposal.expected_revision, proposal.rollback_release,
         proposal.expires_at),
    )
    changed = cursor.fetchone()
    if changed is None:
        raise RollbackRejected("The approval expired or the target preconditions changed.")
    release, revision = changed

    cursor.execute(
        """INSERT INTO enterpriseops_workflow.rollback_receipts
                   (tenant_id, environment, run_id, operation_id, action_id, version, fingerprint,
                    executor_id, service_id, previous_release, release, revision)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT DO NOTHING
           RETURNING executed_at""",
        (*scope.key, proposal.operation_id, proposal.action_id, proposal.version, fingerprint,
         executor_id, proposal.service_id, proposal.expected_release, release, revision),
    )
    inserted = cursor.fetchone()
    if inserted is None:
        raise RollbackRejected("This operation ID or proposal version already has a receipt.")
    return RollbackReceipt(proposal.operation_id, proposal.expected_release, release, revision, inserted[0])


def verify_rollback(
    connection: Connection, scope: RunScope, verifier_id: UUID, proposal: RollbackProposal,
) -> RollbackVerification | None:
    fingerprint = _fingerprint(_snapshot(scope, proposal))
    with scoped_transaction(connection, scope), connection.cursor(row_factory=tuple_row) as cursor:
        _require_permission(cursor, verifier_id, "verify")
        receipt = _find_receipt(cursor, scope, proposal.operation_id, fingerprint)
        if receipt is None:
            return None
        cursor.execute(
            """SELECT release, revision, healthy FROM enterpriseops_workflow.simulator_deployments
                WHERE (tenant_id, environment, run_id, service_id) = (%s, %s, %s, %s)""",
            (*scope.key, proposal.service_id),
        )
        release, revision, healthy = cursor.fetchone()
        verified = healthy and (release, revision) == (receipt.release, receipt.revision)
        return RollbackVerification(verified, release, revision, healthy)
