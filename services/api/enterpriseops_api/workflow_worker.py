"""Process one authorized local workflow delivery."""

import argparse
import json
import os
from pathlib import Path
import sqlite3
from typing import Annotated, Literal
from uuid import UUID

import psycopg
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

from .deployments import read_deployment
from .workflow_intake import LeaseLost, RunScope, TaskResult, claim_task, complete_task, get_task_result


class DeploymentRead(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    schema_version: Annotated[int, Field(ge=1, le=1)]
    kind: Literal["read_deployment_evidence"]
    incident_id: Annotated[str, Field(pattern=r"^INC-[0-9]{1,12}$")]


def process_delivery(
    connection: psycopg.Connection,
    scope: RunScope,
    task_id: UUID,
    evidence_database: Path,
) -> TaskResult | None:
    lease = claim_task(connection, scope, task_id)
    if lease is None:
        return get_task_result(connection, scope, task_id)

    result: dict[str, JsonValue]
    try:
        request = DeploymentRead.model_validate(lease.request)
    except ValidationError:
        result = {"outcome": "invalid_request"}
    else:
        evidence = read_deployment(evidence_database, scope.tenant_id, request.incident_id)
        if evidence is None:
            result = {"outcome": "not_found"}
        else:
            result = {"outcome": "found", "evidence": evidence.model_dump(mode="json")}
    return complete_task(connection, scope, lease, result)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--environment", required=True)
    parser.add_argument("--run-id", type=UUID, required=True)
    parser.add_argument("--task-id", type=UUID, required=True)
    parser.add_argument("--evidence-db", type=Path, required=True)
    args = parser.parse_args()
    dsn = os.environ.get("ENTERPRISEOPS_WORKFLOW_DSN")
    if not dsn:
        parser.error("Set ENTERPRISEOPS_WORKFLOW_DSN to the worker's PostgreSQL connection string.")
    try:
        scope = RunScope(args.tenant, args.environment, args.run_id)
        with psycopg.connect(dsn, connect_timeout=5) as connection:
            result = process_delivery(connection, scope, args.task_id, args.evidence_db)
    except (psycopg.Error, sqlite3.Error, ValueError, LeaseLost):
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
