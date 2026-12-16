"""Queue and read GitHub deployments for a provisioned incident run."""

import argparse
from dataclasses import dataclass, field
import json
import os
import re
from typing import Annotated, Literal
from uuid import UUID

from httpx2 import Client
import psycopg
from pydantic import BaseModel, ConfigDict, Field, JsonValue, PositiveInt, TypeAdapter, ValidationError

from enterpriseops_api.integrations.github_deployments import GitHubRateLimited, GitHubReadError, GitHubSource, read_deployments
from enterpriseops_api.workflows.workflow_intake import OperationConflict, RunScope, accept_task


INCIDENT_READ = "read_github_deployments"
SOURCE_SETTING = "ENTERPRISEOPS_GITHUB_DEPLOYMENT_SOURCES"
IncidentId = Annotated[str, Field(pattern=r"^INC-[0-9]{1,12}$")]
ScopeLabel = Annotated[str, Field(pattern=r"\S")]


class IncidentDeploymentRead(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    schema_version: Annotated[int, Field(ge=1, le=1)]
    kind: Literal["read_github_deployments"]
    incident_id: IncidentId
    repository: str
    github_environment: str
    page: PositiveInt


class DeploymentSourceBinding(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    tenant_id: ScopeLabel
    environment: ScopeLabel
    incident_id: IncidentId
    repository: str
    github_environment: str


DeploymentSources = dict[tuple[str, str, str], GitHubSource]
SOURCE_BINDINGS = TypeAdapter(list[DeploymentSourceBinding])


def configured_sources(raw: str | None) -> DeploymentSources:
    if raw is None:
        return {}
    sources: DeploymentSources = {}
    try:
        for binding in SOURCE_BINDINGS.validate_json(raw):
            key = (binding.tenant_id, binding.environment, binding.incident_id)
            if key in sources:
                raise ValueError
            sources[key] = GitHubSource(binding.repository, binding.github_environment)
    except (ValueError, RecursionError):
        raise ValueError(f"Set {SOURCE_SETTING} to distinct, valid incident source bindings.") from None
    return sources


@dataclass(frozen=True)
class IncidentDeploymentReader:
    sources: DeploymentSources
    token: str = field(repr=False)

    @classmethod
    def from_environment(cls) -> "IncidentDeploymentReader | None":
        sources = configured_sources(os.environ.get(SOURCE_SETTING))
        if not sources:
            return None
        token = os.environ.get("ENTERPRISEOPS_GITHUB_TOKEN", "")
        if not re.fullmatch(r"[\x21-\x7e]+", token):
            raise ValueError("Set ENTERPRISEOPS_GITHUB_TOKEN to a scoped GitHub access token.")
        return cls(sources, token)

    def read(self, scope: RunScope, request: IncidentDeploymentRead) -> dict[str, JsonValue]:
        source = self.sources.get((scope.tenant_id, scope.environment, request.incident_id))
        if source is None or (source.repository, source.environment) != (request.repository, request.github_environment):
            return {"outcome": "source_unavailable", "source": "github"}
        try:
            with Client(trust_env=False) as client:
                page = read_deployments(client, source, self.token, page=request.page)
        except GitHubRateLimited as error:
            return {"outcome": "rate_limited", "source": "github",
                    "retry_after_seconds": error.retry_after_seconds, "reset_at_epoch": error.reset_at_epoch}
        except GitHubReadError as error:
            if error.retryable:
                raise
            return {"outcome": "source_unavailable", "source": "github"}

        return {"outcome": "found" if page.records else "not_found", "source": "github",
                "incident_id": request.incident_id, "page": request.page, "deployments": page.model_dump(mode="json")}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--environment", required=True)
    parser.add_argument("--run-id", type=UUID, required=True)
    parser.add_argument("--operation-id", type=UUID, required=True)
    parser.add_argument("--incident-id", required=True)
    parser.add_argument("--page", type=int, default=1)
    args = parser.parse_args()
    try:
        scope = RunScope(args.tenant, args.environment, args.run_id)
        sources = configured_sources(os.environ.get(SOURCE_SETTING))
        source = sources.get((scope.tenant_id, scope.environment, args.incident_id))
        if source is None:
            parser.error("This incident has no configured GitHub deployment source in the selected scope.")
        task = IncidentDeploymentRead(
            schema_version=1, kind=INCIDENT_READ, incident_id=args.incident_id, repository=source.repository,
            github_environment=source.environment, page=args.page,
        )
    except ValidationError:
        parser.error("Use an incident ID and a positive page number.")
    except ValueError as error:
        parser.error(str(error))

    dsn = os.environ.get("ENTERPRISEOPS_INTAKE_DSN", "")
    if not dsn.strip():
        parser.error("Set ENTERPRISEOPS_INTAKE_DSN to the workflow intake connection string.")
    try:
        with psycopg.connect(dsn, connect_timeout=5, options="-c statement_timeout=5000") as connection:
            receipt = accept_task(connection, scope, args.operation_id, task.model_dump(mode="json"))
    except OperationConflict:
        parser.exit(1, "The operation ID was already accepted with a different deployment request.\n")
    except psycopg.Error:
        parser.exit(1, "The deployment request could not be queued.\n")
    print(json.dumps({"task_id": str(receipt.task_id), "operation_id": str(receipt.operation_id),
                      "accepted_at": receipt.accepted_at.isoformat()}))


if __name__ == "__main__":
    main()
