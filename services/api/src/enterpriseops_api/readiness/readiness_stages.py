"""Persist bounded profile and report stages for an assigned assessment."""
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
from typing import Literal

from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from enterpriseops_api.readiness.readiness_review import findings
from enterpriseops_api.readiness.run_readiness import save_report
from enterpriseops_api.workflows.workflow_intake import RunScope, scoped_transaction


class ReviewAction(BaseModel):
    check: str = Field(min_length=1)
    action: str = Field(min_length=1)


class ReviewResult(BaseModel):
    status: Literal["ready", "blocked", "incomplete"]
    actions: list[ReviewAction]


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def profile_hash(report):
    return digest({k: v for k, v in report.items() if k not in {"observed_at", "review"}})


def record_profile(connection, contract, run_id, action_id, assessment_id, profile):
    scope = RunScope(contract.tenant, contract.environment, run_id)
    if (profile["table"], profile["tenant"], profile["environment"]) != (
            contract.table.model_dump(), contract.tenant, contract.environment):
        raise ValueError("Profile does not match its assessment contract.")
    key = (*scope.key, action_id, assessment_id)
    hashes = (digest(contract.model_dump()), profile_hash(profile))
    with scoped_transaction(connection, scope):
        published = connection.execute("""SELECT report FROM enterpriseops_workflow.readiness_reports
            WHERE (tenant_id,environment,run_id,action_id,assessment_id)=(%s,%s,%s,%s,%s)""", key).fetchone()
        if published and profile_hash(published[0]) != hashes[1]:
            raise ValueError("Assessment ID already identifies different published evidence.")
        connection.execute("""INSERT INTO enterpriseops_workflow.readiness_profiles
            (tenant_id, environment, run_id, action_id, assessment_id, contract_hash, evidence_hash, profile)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""", (*key, *hashes, Jsonb(profile)))
        row = connection.execute("""SELECT contract_hash, evidence_hash, profile FROM enterpriseops_workflow.readiness_profiles
            WHERE (tenant_id,environment,run_id,action_id,assessment_id)=(%s,%s,%s,%s,%s)""", key).fetchone()
        if row[:2] != hashes:
            raise ValueError("Assessment ID already identifies a different profile.")
    return row[2]


def finish_profile(connection, contract, run_id, action_id, assessment_id, reviewer_python=None):
    scope = RunScope(contract.tenant, contract.environment, run_id)
    with scoped_transaction(connection, scope):
        row = connection.execute("""SELECT p.contract_hash, p.profile, r.report
            FROM enterpriseops_workflow.readiness_profiles p
            LEFT JOIN enterpriseops_workflow.readiness_reports r
            USING (tenant_id,environment,run_id,action_id,assessment_id)
            WHERE (p.tenant_id,p.environment,p.run_id,p.action_id,p.assessment_id)=(%s,%s,%s,%s,%s)""",
            (*scope.key, action_id, assessment_id)).fetchone()
    if not row or row[0] != digest(contract.model_dump()):
        raise ValueError("No matching profile for this assignment and contract.")
    profile = row[1]
    if row[2] is not None:
        if profile_hash(row[2]) != profile_hash(profile):
            raise ValueError("Published report conflicts with the recorded profile.")
        return row[2]
    if reviewer_python:
        # Only aggregate evidence crosses the process boundary.
        env = {k: os.environ[k] for k in ("PATH", "HOME") if k in os.environ}
        env.update(CREWAI_DISABLE_TELEMETRY="true", OTEL_SDK_DISABLED="true", CREWAI_TRACING_ENABLED="false")
        result = subprocess.run([reviewer_python, str(Path(__file__).with_name("readiness_review.py"))],
                                env=env, input=json.dumps(profile), capture_output=True, text=True, timeout=30)
        if result.returncode:
            raise ValueError("Readiness reviewer failed. Resume the saved profile.")
        review = ReviewResult.model_validate_json(result.stdout).model_dump()
    else:
        review = findings(profile)
    return save_report(connection, run_id, action_id, assessment_id, profile | {"review": review})
