"""Resolve and finish a single assigned readiness review."""
from uuid import UUID

from fastapi import APIRouter, Response
from pydantic import BaseModel, ConfigDict, Field

from enterpriseops_api.approvals.approval_api import Credential, _session, approval_error
from enterpriseops_api.readiness.readiness_review import findings
from enterpriseops_api.readiness.readiness_stages import ReviewResult, profile_hash
from enterpriseops_api.readiness.run_readiness import insert_report


class Completion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    evidence_hash: str = Field(pattern="^[a-f0-9]{64}$")
    review: ReviewResult


def assignment(cursor, session, action_id, assessment_id):
    allowed, = cursor.execute("SELECT enterpriseops_workflow.lock_readiness_assignment(%s,%s,%s)",
                              (action_id, assessment_id, session.principal_id)).fetchone()
    if not allowed:
        raise approval_error(404, "No readiness assignment for this session.")
    row = cursor.execute("""SELECT p.evidence_hash, p.profile, r.report
        FROM enterpriseops_workflow.readiness_profiles p
        LEFT JOIN enterpriseops_workflow.readiness_reports r
        USING (tenant_id,environment,run_id,action_id,assessment_id)
        WHERE (p.tenant_id,p.environment,p.run_id,p.action_id,p.assessment_id)=(%s,%s,%s,%s,%s)""",
        (*session.scope.key, action_id, assessment_id)).fetchone()
    if not row:
        raise approval_error(404, "No matching profile.")
    if row[2] is not None and profile_hash(row[2]) != row[0]:
        raise approval_error(409, "Published report conflicts with the assigned profile.")
    return row


def create_readiness_delegation_router(dsn):
    router = APIRouter()
    path = "/v1/approval-runs/{run_id}/proposals/{action_id}/readiness/{assessment_id}/review"

    @router.get(path)
    def load(run_id: UUID, action_id: UUID, assessment_id: UUID, credentials: Credential, response: Response):
        with _session(dsn, run_id, credentials) as (cursor, session):
            digest, profile, report = assignment(cursor, session, action_id, assessment_id)
        response.headers["Cache-Control"] = "no-store"
        return {"run_id": run_id, "action_id": action_id, "assessment_id": assessment_id,
                "evidence_hash": digest, "profile": profile if report is None else None, "report": report}

    @router.post(path)
    def publish(run_id: UUID, action_id: UUID, assessment_id: UUID, body: Completion, credentials: Credential,
                response: Response):
        with _session(dsn, run_id, credentials) as (cursor, session):
            digest, profile, report = assignment(cursor, session, action_id, assessment_id)
            review = body.review.model_dump()
            if digest != body.evidence_hash or review != findings(profile):
                raise approval_error(409, "Review does not match the assigned evidence.")
            if report is None:
                try:
                    report = insert_report(cursor, session.scope, action_id, assessment_id, profile | {"review": review})
                except ValueError:
                    raise approval_error(409, "Assessment already has a different report.") from None
        response.headers["Cache-Control"] = "no-store"
        return report

    return router
