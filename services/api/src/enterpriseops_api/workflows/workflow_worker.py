"""Process one authorized local workflow delivery."""

import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import sqlite3
from typing import Annotated, Literal
from uuid import UUID

import psycopg
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

from enterpriseops_api.simulation.deployments import read_deployment
from enterpriseops_api.integrations.github_deployments import GitHubReadError
from enterpriseops_api.integrations.incident_deployments import INCIDENT_READ, IncidentDeploymentRead, IncidentDeploymentReader
from enterpriseops_api.simulation.simulator import RollbackRejected, execute_queued_rollback, verify_rollback
from enterpriseops_api.incidents.runbook_policy import RunbookBlocked, RunbookPolicy, configured_runbooks
from enterpriseops_api.workflows.workflow_intake import LeaseLost, RunScope, TaskLease, TaskResult, claim_task, complete_task, get_task_result


class DeploymentRead(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    schema_version: Annotated[int, Field(ge=1, le=1)]
    kind: Literal["read_deployment_evidence"]
    incident_id: Annotated[str, Field(pattern=r"^INC-[0-9]{1,12}$")]


def process_delivery(
    connection: psycopg.Connection,
    scope: RunScope,
    task_id: UUID,
    evidence_database: Path | None,
    *,
    rollback_executor: UUID | None = None,
    rollback_verifier: UUID | None = None,
    github_reader: IncidentDeploymentReader | None = None, runbooks: RunbookPolicy | None = None,
) -> TaskResult | None:
    lease = claim_task(connection, scope, task_id)
    if lease is None:
        return get_task_result(connection, scope, task_id)

    kind = lease.request.get("kind")
    if kind == "execute_approved_rollback":
        if rollback_executor is None or rollback_verifier is None:
            raise ValueError("The rollback worker needs configured executor and verifier identities.")
        result = _process_rollback(connection, scope, lease, rollback_executor, rollback_verifier, evidence_database, runbooks)
    elif kind == INCIDENT_READ:
        try:
            request = IncidentDeploymentRead.model_validate(lease.request)
        except ValidationError:
            result = {"outcome": "invalid_request"}
        else:
            result = github_reader.read(scope, request) if github_reader is not None else {
                "outcome": "source_unavailable", "source": "github",
            }
    else:
        result = _read_evidence(scope, lease, evidence_database)
    return complete_task(connection, scope, lease, result)


def _read_evidence(scope: RunScope, lease: TaskLease, evidence_database: Path | None) -> dict[str, JsonValue]:
    try:
        request = DeploymentRead.model_validate(lease.request)
    except ValidationError:
        return {"outcome": "invalid_request"}
    if evidence_database is None:
        raise ValueError("Deployment reads require an evidence database.")
    evidence = read_deployment(evidence_database, scope.tenant_id, request.incident_id)
    if evidence is None:
        return {"outcome": "not_found"}
    return {"outcome": "found", "evidence": evidence.model_dump(mode="json")}


def _process_rollback(
    connection: psycopg.Connection, scope: RunScope, lease: TaskLease, executor_id: UUID, verifier_id: UUID,
    evidence_database: Path | None, runbooks: RunbookPolicy | None,
) -> dict[str, JsonValue]:
    try:
        receipt, proposal = execute_queued_rollback(connection, scope, executor_id, lease, evidence_database=evidence_database, runbooks=runbooks)
    except ValidationError:
        return {"outcome": "invalid_request"}
    except RunbookBlocked as error:
        return {"outcome": "blocked", "runbook_block": str(error)}
    except RollbackRejected as error:
        blocked = {"outcome": "blocked", "reason": str(error)}
        if error.reason_code is not None:
            blocked["reason_code"] = error.reason_code
        return blocked

    verification = verify_rollback(connection, scope, verifier_id, proposal)
    if verification is None:
        raise ValueError("The rollback receipt is unavailable for verification.")
    return {
        "outcome": "verified" if verification.verified else "verification_failed",
        "receipt": asdict(receipt) | {
            "operation_id": str(receipt.operation_id), "executed_at": receipt.executed_at.isoformat(),
        },
        "verification": asdict(verification),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--environment", required=True)
    parser.add_argument("--run-id", type=UUID, required=True)
    parser.add_argument("--task-id", type=UUID, required=True)
    parser.add_argument("--evidence-db", type=Path, default=os.environ.get("ENTERPRISEOPS_EVIDENCE_DB"),
                        help="SQLite release ledger (defaults to ENTERPRISEOPS_EVIDENCE_DB)")
    args = parser.parse_args()
    dsn = os.environ.get("ENTERPRISEOPS_WORKFLOW_DSN")
    if not dsn:
        parser.error("Set ENTERPRISEOPS_WORKFLOW_DSN to the worker's PostgreSQL connection string.")
    try:
        scope = RunScope(args.tenant, args.environment, args.run_id)
        executor = os.environ.get("ENTERPRISEOPS_ROLLBACK_EXECUTOR_ID")
        verifier = os.environ.get("ENTERPRISEOPS_ROLLBACK_VERIFIER_ID")
        with psycopg.connect(dsn, connect_timeout=5) as connection:
            result = process_delivery(
                connection, scope, args.task_id, args.evidence_db,
                rollback_executor=UUID(executor) if executor else None,
                rollback_verifier=UUID(verifier) if verifier else None,
                github_reader=IncidentDeploymentReader.from_environment(),
                runbooks=RunbookPolicy(configured_runbooks(os.environ.get("ENTERPRISEOPS_RUNBOOK_SOURCES"))),
            )
    except (psycopg.Error, sqlite3.Error, ValueError, GitHubReadError, LeaseLost):
        parser.exit(1, "The workflow delivery could not be completed.\n")

    if result is None:
        print(json.dumps({"status": "not_claimed"}))
        raise SystemExit(75)
    print(json.dumps({
        "status": "completed",
        "completed_at": result.completed_at.isoformat(),
        "result": result.result,
    }))


if __name__ == "__main__":
    main()
