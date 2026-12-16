"""Save and read schema evidence for an exact assigned investigation."""
from hashlib import sha256
import json
from uuid import UUID

from fastapi import APIRouter, Response
from psycopg import Connection
from psycopg.types.json import Jsonb

from enterpriseops_api.approvals.approval_api import Credential, _session, _proposal_view
from enterpriseops_api.workflows.workflow_intake import RunScope, scoped_transaction


def save_report(connection: Connection, run_id: UUID, action_id: UUID, assessment_id: UUID, report: dict) -> dict:
    scope = RunScope(report["tenant"], report["environment"], run_id)
    with scoped_transaction(connection, scope), connection.cursor() as cursor:
        return insert_report(cursor, scope, action_id, assessment_id, report)


def insert_report(cursor, scope, action_id, assessment_id, report):
    evidence = {key: value for key, value in report.items() if key != "observed_at"}
    digest = sha256(json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    inserted = cursor.execute(
        """INSERT INTO enterpriseops_workflow.readiness_reports
               (tenant_id, environment, run_id, action_id, assessment_id, evidence_hash, report)
           VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING assessment_id""",
        (*scope.key, action_id, assessment_id, digest, Jsonb(report)),
    ).fetchone()
    if inserted is None:
        existing = cursor.execute(
            """SELECT evidence_hash, report FROM enterpriseops_workflow.readiness_reports
                WHERE (tenant_id, environment, run_id, action_id, assessment_id) = (%s,%s,%s,%s,%s)""",
            (*scope.key, action_id, assessment_id),
        ).fetchone()
        if existing is None or existing[0] != digest:
            raise ValueError("The assessment ID already identifies different evidence.")
        return existing[1]
    return report


def create_readiness_router(dsn: str) -> APIRouter:
    router = APIRouter()

    @router.get("/v1/approval-runs/{run_id}/proposals/{action_id}/readiness", operation_id="readRunReadiness")
    def readiness(run_id: UUID, action_id: UUID, credentials: Credential, response: Response) -> list[dict]:
        with _session(dsn, run_id, credentials) as (cursor, session):
            _proposal_view(cursor, session, action_id)
            rows = cursor.execute(
                """SELECT report FROM enterpriseops_workflow.readiness_reports
                    WHERE (tenant_id, environment, run_id, action_id) = (%s, %s, %s, %s)
                    ORDER BY saved_at DESC, assessment_id DESC LIMIT 10""",
                (*session.scope.key, action_id),
            ).fetchall()
        response.headers["Cache-Control"] = "no-store"
        return [row[0] for row in rows]

    return router
