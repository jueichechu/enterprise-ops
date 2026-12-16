"""Expose proposal review for a session bound to one simulator run."""

from contextlib import contextmanager
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Response, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
import psycopg
from psycopg import Cursor
from psycopg.rows import tuple_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from enterpriseops_api.simulation.deployments import (
    LEGACY_RELEASE_EVIDENCE_REASONS, ReleaseEvidenceFailure, ReleaseEvidenceUnavailable, deployment_incident_ids,
    deployment_record_id, read_bound_release,
)
from enterpriseops_api.integrations.incident_deployments import INCIDENT_READ, DeploymentSources, IncidentDeploymentRead
from enterpriseops_api.models import DeploymentEvidence
from enterpriseops_api.simulation.simulator import (
    Decision, Fingerprint, RollbackDelivery, RollbackForbidden, RollbackProposal, RollbackRejected,
    Version, record_rollback_decision, record_rollback_proposal,
)
from enterpriseops_api.incidents.runbook_policy import RunbookBlocked, RunbookPolicy
from enterpriseops_api.workflows.workflow_intake import OperationConflict, RunScope, bind_run_scope, enqueue_task, workflow_transaction


Credential = Annotated[HTTPAuthorizationCredentials | None, Security(HTTPBearer(auto_error=False))]


class ProposalMatch(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    version: Version
    fingerprint: Fingerprint


class ApprovalInput(ProposalMatch):
    decision: Decision


class DeploymentCollectionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation_id: UUID


class DeploymentCollectionReceipt(BaseModel):
    task_id: UUID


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
    runbook_block: str | None = Field(default=None, exclude_if=lambda value: value is None)
    outcome: Literal["queued", "processing", "verified", "verification_failed", "blocked", "invalid_request"]
    verification: VerificationView | None = None
    reason_code: ReleaseEvidenceFailure | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="before")
    @classmethod
    def project_block_reason(cls, result):
        if not isinstance(result, dict):
            return result
        code = None
        if result.get("outcome") == "blocked":
            code = result.get("reason_code")
            legacy = result.get("reason")
            if code is None and isinstance(legacy, str):
                code = LEGACY_RELEASE_EVIDENCE_REASONS.get(legacy)
        return result | {"reason_code": code if code in ("release_evidence_unavailable", "release_evidence_mismatch") else None}


class ProposalView(BaseModel):
    tenant_id: str
    environment: str
    proposal: RollbackProposal
    fingerprint: Fingerprint
    can_decide: bool
    decision: RecordedDecision | None
    delivery: DeliveryView | None
    deployment_incident_id: str | None = None
    incident_id: str | None = None
    runbook_block: str | None = None
    release_evidence_blocked: bool = False
    can_replace: bool = False


class ProposalReleaseEvidence(BaseModel):
    proposal_fingerprint: Fingerprint
    evidence: DeploymentEvidence


class PublishedReplacement(ProposalMatch):
    operation_id: UUID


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


def _deployment_request(view: ProposalView, sources: DeploymentSources) -> IncidentDeploymentRead | None:
    eligible = [(incident, sources[(view.tenant_id, view.environment, incident)])
                for incident in deployment_incident_ids(view.proposal.evidence_refs)
                if (view.tenant_id, view.environment, incident) in sources]
    if len(eligible) != 1:
        return None
    incident, source = eligible[0]
    return IncidentDeploymentRead(
        schema_version=1, kind=INCIDENT_READ, incident_id=incident,
        repository=source.repository, github_environment=source.environment, page=1,
    )


def _can_propose(cursor: Cursor, session: ApprovalSession) -> bool:
    allowed, = cursor.execute(
        "SELECT enterpriseops_workflow.lock_simulator_permission(%s, 'propose')", (session.principal_id,),
    ).fetchone()
    return allowed


def _has_release_block(view: ProposalView) -> bool:
    return view.delivery is not None and view.delivery.outcome == "blocked" and view.delivery.reason_code is not None


def create_approval_router(
    dsn: str, sources: DeploymentSources | None = None, *, evidence_database: Path, proposal_dsn: str | None = None,
    runbooks: RunbookPolicy | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/v1/approval-runs/{run_id}/proposals/{action_id}")
    sources = sources or {}
    runbooks = runbooks or RunbookPolicy({})

    @router.get("", operation_id="readRollbackProposal")
    def read_proposal(run_id: UUID, action_id: UUID, credentials: Credential, response: Response) -> ProposalView:
        with _session(dsn, run_id, credentials) as (cursor, session):
            view = _proposal_view(cursor, session, action_id)
            incidents = deployment_incident_ids(view.proposal.evidence_refs)
            view.incident_id = next(iter(incidents)) if len(incidents) == 1 else None
            collection = _deployment_request(view, sources)
            view.deployment_incident_id = collection.incident_id if collection is not None else None
            if proposal_dsn and _has_release_block(view):
                view.can_replace = _can_propose(cursor, session)
            if view.can_decide and view.decision is None:
                try:
                    read_bound_release(evidence_database, session.scope.tenant_id, view.proposal)
                except ReleaseEvidenceUnavailable:
                    view.release_evidence_blocked = True
                try:
                    runbooks.verify(session.scope, view.proposal.evidence_refs)
                except RunbookBlocked as error:
                    view.runbook_block = str(error)
        response.headers["Cache-Control"] = "no-store"
        return view

    @router.get("/release-evidence", operation_id="readProposalReleaseEvidence")
    def read_release_evidence(
        run_id: UUID, action_id: UUID, credentials: Credential, response: Response,
    ) -> ProposalReleaseEvidence | None:
        response.headers["Cache-Control"] = "no-store"
        with _session(dsn, run_id, credentials) as (cursor, session):
            view = _proposal_view(cursor, session, action_id)
            try:
                evidence = read_bound_release(evidence_database, session.scope.tenant_id, view.proposal)
            except ReleaseEvidenceUnavailable as error:
                raise approval_error(503, str(error)) from None
            return ProposalReleaseEvidence(proposal_fingerprint=view.fingerprint, evidence=evidence) if evidence else None

    @router.post("/replacement", status_code=201, operation_id="publishReplacementRollback")
    def publish_replacement(
        run_id: UUID, action_id: UUID, body: ProposalMatch, credentials: Credential, response: Response,
    ) -> PublishedReplacement:
        if not proposal_dsn:
            raise approval_error(404, "Publishing replacements is unavailable.")
        with _session(proposal_dsn, run_id, credentials) as (cursor, session):
            if not _can_propose(cursor, session):
                raise approval_error(403, "This session cannot publish proposals in this run.")
            locked = cursor.execute(
                "SELECT * FROM enterpriseops_workflow.lock_rollback_proposal(%s)", (action_id,),
            ).fetchone()
            if locked is None:
                raise approval_error(404, "No proposal exists in this run.")
            if locked != (body.version, body.fingerprint):
                raise approval_error(409, "The proposal changed. Refresh the review.")
            view = _proposal_view(cursor, session, action_id)
            if not _has_release_block(view):
                raise approval_error(409, "A release evidence block is required to publish a replacement.")
            prior = view.proposal
            receipt = cursor.execute(
                """SELECT 1 FROM enterpriseops_workflow.rollback_receipts
                    WHERE (tenant_id, environment, run_id, operation_id) = (%s, %s, %s, %s)""",
                (*session.scope.key, prior.operation_id),
            ).fetchone()
            if receipt is not None:
                raise approval_error(409, "The original rollback already has an execution receipt.")
            target = cursor.execute(
                "SELECT * FROM enterpriseops_workflow.lock_replacement_target(%s)", (action_id,),
            ).fetchone()
            if target is None or target[0] == target[1]:
                raise approval_error(409, "The simulator has no eligible rollback target in this run.")
            release, rollback_release, revision = target
            reference = deployment_record_id(session.scope.tenant_id, prior.service_id, release)
            references = tuple(dict.fromkeys(
                reference if ref.startswith("deployment-records/") else ref for ref in prior.evidence_refs
            ))
            try:
                replacement = RollbackProposal.model_validate(prior.model_dump() | {
                    "version": prior.version + 1, "operation_id": uuid4(), "expected_revision": revision,
                    "expected_release": release, "rollback_release": rollback_release, "evidence_refs": references,
                    "expires_at": datetime.now(timezone.utc) + timedelta(minutes=30),
                })
            except ValidationError:
                raise approval_error(409, "The current simulator target cannot be reviewed for rollback.") from None
            try:
                evidence = read_bound_release(evidence_database, session.scope.tenant_id, replacement)
            except ReleaseEvidenceUnavailable as error:
                raise approval_error(412, str(error)) from None
            if evidence is None:
                raise approval_error(412, "The proposal has no linked release record.")
            fingerprint = record_rollback_proposal(cursor, session.scope, session.principal_id, replacement)
        response.headers["Cache-Control"] = "no-store"
        return PublishedReplacement(version=replacement.version, fingerprint=fingerprint, operation_id=replacement.operation_id)

    @router.post("/deployment-evidence", operation_id="queueRunDeploymentEvidence", status_code=202)
    def collect_evidence(
        run_id: UUID, action_id: UUID, body: DeploymentCollectionInput, credentials: Credential, response: Response,
    ) -> DeploymentCollectionReceipt:
        with _session(dsn, run_id, credentials) as (cursor, session):
            scope = session.scope
            # Serialize collection requests for this run and hold the proposal stable while selecting its source.
            lock_key = json.dumps(["deployment_collection", scope.tenant_id, scope.environment, str(scope.run_id)])
            cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (lock_key,))
            cursor.execute("SELECT * FROM enterpriseops_workflow.lock_rollback_proposal(%s)", (action_id,))
            if cursor.fetchone() is None:
                raise approval_error(404, "No proposal exists in this run.")
            task = _deployment_request(_proposal_view(cursor, session, action_id), sources)
            if task is None:
                raise approval_error(404, "This proposal has no configured GitHub deployment source.")

            command = task.model_dump(mode="json")
            existing = cursor.execute(
                """SELECT 1 FROM enterpriseops_workflow.accepted_tasks
                    WHERE (tenant_id, environment, run_id, operation_id) = (%s, %s, %s, %s)""",
                (*scope.key, body.operation_id),
            ).fetchone()
            if existing is None:
                pending = cursor.execute(
                    """SELECT 1 FROM enterpriseops_workflow.accepted_tasks AS task
                       JOIN enterpriseops_workflow.dispatch_outbox AS delivery
                         USING (tenant_id, environment, run_id, task_id)
                       WHERE (task.tenant_id, task.environment, task.run_id) = (%s, %s, %s)
                         AND task.request = %s AND delivery.completed_at IS NULL LIMIT 1""",
                    (*scope.key, Jsonb(command)),
                ).fetchone()
                if pending is not None:
                    raise approval_error(409, "Deployment evidence collection is already queued for this incident.")
            try:
                receipt = enqueue_task(cursor, scope, body.operation_id, command)
            except OperationConflict:
                raise approval_error(409, "The operation ID was already accepted with a different request.") from None
        response.headers["Cache-Control"] = "no-store"
        return DeploymentCollectionReceipt(task_id=receipt.task_id)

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
                # The proposal lock held by record_rollback_decision also serializes delivery recovery.
                existing = None if created else _proposal_view(cursor, session, action_id).decision
                task_id = existing.task_id if existing is not None else None
                cursor.execute("SELECT %s > statement_timestamp()", (view.proposal.expires_at,))
                active, = cursor.fetchone()
                if revoked_at is None and (created or active):
                    if task_id is None:
                        try:
                            read_bound_release(evidence_database, session.scope.tenant_id, view.proposal)
                        except ReleaseEvidenceUnavailable as error:
                            # A raised error rolls back the decision and any work in this transaction.
                            raise approval_error(412, str(error)) from None
                        try:
                            runbooks.verify(session.scope, view.proposal.evidence_refs)
                        except RunbookBlocked as error:
                            raise approval_error(424, str(error)) from None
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
        response.headers["Cache-Control"] = "no-store"
        return RecordedDecision(
            decision=body.decision, decided_at=decided_at, revoked_at=revoked_at, task_id=task_id,
        )

    return router
