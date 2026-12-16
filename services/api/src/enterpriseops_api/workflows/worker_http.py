"""Authenticated HTTP entry point for a private Cloud Tasks worker service."""

from dataclasses import dataclass
import os
from pathlib import Path
import re
import sqlite3
from uuid import UUID

from fastapi import FastAPI, Response
from jwt.exceptions import PyJWKSetError, PyJWTError
import psycopg

from enterpriseops_api.approvals.approval_api import Credential, approval_error
from enterpriseops_api.simulation.deployments import DEFAULT_DATABASE
from enterpriseops_api.integrations.github_deployments import GitHubReadError
from enterpriseops_api.auth.identity_sessions import IdentityUnavailable, IdentityVerifier
from enterpriseops_api.integrations.incident_deployments import IncidentDeploymentReader
from enterpriseops_api.workflows.workflow_delivery import DeliveryMessage, WORKER_PATH, worker_origin
from enterpriseops_api.workflows.workflow_intake import LeaseLost
from enterpriseops_api.incidents.runbook_policy import RunbookPolicy, configured_runbooks
from enterpriseops_api.workflows.workflow_worker import process_delivery


GOOGLE_ISSUER = "https://accounts.google.com"
GOOGLE_KEYS = "https://www.googleapis.com/oauth2/v3/certs"


@dataclass(frozen=True)
class WorkerConfig:
    dsn: str
    url: str
    invoker_subject: str
    evidence_database: Path = DEFAULT_DATABASE
    rollback_executor: UUID | None = None
    rollback_verifier: UUID | None = None
    github_reader: IncidentDeploymentReader | None = None
    runbooks: RunbookPolicy | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "url", worker_origin(self.url))
        if not self.dsn.strip() or not re.fullmatch(r"[0-9]+", self.invoker_subject):
            raise ValueError("Configure the worker database role and numeric service account ID.")
        if (self.rollback_executor is None) != (self.rollback_verifier is None):
            raise ValueError("Configure the rollback executor and verifier together.")


def create_worker_app(config: WorkerConfig, *, jwks_url: str = GOOGLE_KEYS) -> FastAPI:
    app = FastAPI(title="EnterpriseOps workflow worker", openapi_url=None)
    verifier = IdentityVerifier(
        GOOGLE_ISSUER, config.url, jwks_url, authorized_party=config.invoker_subject,
    )

    @app.post(WORKER_PATH, status_code=204)
    def deliver(request: DeliveryMessage, credentials: Credential) -> Response:
        if credentials is None:
            raise approval_error(401, "A worker identity token is required.")
        try:
            identity = verifier.verify(credentials.credentials)
        except (IdentityUnavailable, PyJWKSetError):
            raise approval_error(503, "The worker signing keys are unavailable.") from None
        except (PyJWTError, OverflowError, ValueError, TypeError):
            raise approval_error(401, "A valid worker identity token is required.") from None
        if identity.subject != config.invoker_subject:
            raise approval_error(403, "This identity cannot invoke the worker.")
        try:
            with psycopg.connect(
                config.dsn, connect_timeout=5, options="-c statement_timeout=3000 -c lock_timeout=1000",
            ) as connection:
                result = process_delivery(
                    connection, request.scope, request.task_id, config.evidence_database,
                    rollback_executor=config.rollback_executor, rollback_verifier=config.rollback_verifier,
                    github_reader=config.github_reader, runbooks=config.runbooks,
                )
        except (psycopg.Error, sqlite3.Error, ValueError, GitHubReadError, LeaseLost):
            raise approval_error(503, "The worker could not complete this delivery.") from None
        if result is None:
            raise approval_error(409, "This delivery has no committed result yet.")
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    return app


def from_environment() -> FastAPI:
    executor = os.environ.get("ENTERPRISEOPS_ROLLBACK_EXECUTOR_ID")
    verifier = os.environ.get("ENTERPRISEOPS_ROLLBACK_VERIFIER_ID")
    return create_worker_app(WorkerConfig(
        os.environ["ENTERPRISEOPS_WORKFLOW_DSN"],
        os.environ["ENTERPRISEOPS_TASK_WORKER_URL"],
        os.environ["ENTERPRISEOPS_TASK_INVOKER_SUBJECT"],
        Path(os.environ.get("ENTERPRISEOPS_EVIDENCE_DB", DEFAULT_DATABASE)),
        UUID(executor) if executor else None,
        UUID(verifier) if verifier else None,
        github_reader=IncidentDeploymentReader.from_environment(),
        runbooks=RunbookPolicy(configured_runbooks(os.environ.get("ENTERPRISEOPS_RUNBOOK_SOURCES"))),
    ))
