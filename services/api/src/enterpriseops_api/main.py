from pathlib import Path
import os
import sqlite3
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Path as PathParam, Response

from enterpriseops_api.approvals.approval_api import create_approval_router
from enterpriseops_api.simulation.deployments import DEFAULT_DATABASE, check_store, read_deployment
from enterpriseops_api.auth.identity_sessions import IdentityConfig, create_identity_session_router
from enterpriseops_api.incidents.incident_delegations import create_delegation_router
from enterpriseops_api.integrations.incident_deployments import SOURCE_SETTING, DeploymentSources, configured_sources
from enterpriseops_api.mcp.incident_mcp import create_incident_mcp_router
from enterpriseops_api.inference.evidence_summary import create_summary_router
from enterpriseops_api.inference.summary_cache import configured_cache
from enterpriseops_api.inference.summary_provider import SummaryProvider
from enterpriseops_api.retrieval.embeddings import SentenceEncoder
from enterpriseops_api.retrieval.investigation_search import create_search_router
from enterpriseops_api.incidents.investigation_activity import create_investigation_activity_router
from enterpriseops_api.models import DeploymentEvidence
from enterpriseops_api.incidents.run_runbook import create_runbook_router
from enterpriseops_api.integrations.gcs_runbooks import read_configured_runbook
from enterpriseops_api.incidents.runbook_policy import Reader, RunbookPolicy, Sources, configured_runbooks
from enterpriseops_api.readiness.readiness_delegations import create_readiness_delegation_router
from enterpriseops_api.readiness.run_readiness import create_readiness_router
from enterpriseops_api.incidents.run_deployment_evidence import create_run_deployment_router

CustomerId = Annotated[str, PathParam(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=64)]
IncidentId = Annotated[str, PathParam(pattern=r"^INC-[0-9]{1,12}$", max_length=16)]


def create_app(
    database: Path, *, encoder: SentenceEncoder | None = None, approval_dsn: str | None = None, identity: IdentityConfig | None = None,
    summary_cache=None, summary_provider: SummaryProvider | None = None, runbook_sources: Sources | None = None, runbook_reader: Reader = read_configured_runbook,
    runbook_origin: Literal["gcs", "synthetic"] = "gcs",
    github_sources: DeploymentSources | None = None, proposal_dsn: str | None = None,
) -> FastAPI:
    app = FastAPI(title="EnterpriseOps evidence service", version="1.0.0")
    if approval_dsn:
        runbooks = RunbookPolicy(runbook_sources or {}, runbook_reader)
        app.include_router(create_approval_router(
            approval_dsn, github_sources, evidence_database=database, proposal_dsn=proposal_dsn,
            runbooks=runbooks,
        ))
        app.include_router(create_runbook_router(approval_dsn, runbook_sources or {}, runbook_reader, runbook_origin))
        app.include_router(create_delegation_router(approval_dsn))
        app.include_router(create_readiness_delegation_router(approval_dsn))
        if summary_provider:
            app.include_router(create_summary_router(approval_dsn, database, summary_provider, cache=summary_cache))
            app.include_router(create_summary_router(approval_dsn, database, summary_provider, tool_choice=True, runbooks=runbooks))
            app.include_router(create_incident_mcp_router(approval_dsn, database, summary_provider, runbooks, encoder))
        app.include_router(create_search_router(approval_dsn, encoder))
        app.include_router(create_readiness_router(approval_dsn))
        app.include_router(create_run_deployment_router(approval_dsn, github_sources or {}))
        app.include_router(create_investigation_activity_router(approval_dsn, github_sources or {}))
    if identity is not None:
        app.include_router(create_identity_session_router(identity))

    @app.get("/health", operation_id="checkHealth")
    def health() -> dict[str, Literal["ok"]]:
        try:
            check_store(database)
        except sqlite3.Error as error:
            raise HTTPException(503, "Evidence store unavailable") from error
        return {"status": "ok"}

    @app.get(
        "/v1/customers/{customerId}/incidents/{incidentId}/deployment",
        operation_id="readDeploymentEvidence",
        responses={404: {"description": "No deployment in this scope"}, 503: {"description": "Evidence store unavailable"}},
    )
    def deployment(customerId: CustomerId, incidentId: IncidentId, response: Response) -> DeploymentEvidence:
        response.headers["Cache-Control"] = "no-store"
        try:
            evidence = read_deployment(database, customerId, incidentId)
        except (sqlite3.Error, ValueError) as error:
            raise HTTPException(503, "Evidence store unavailable") from error
        if evidence is None:
            raise HTTPException(404, "Deployment evidence not found")
        return evidence

    return app


def environment_app(runbook_sources: Sources, runbook_reader: Reader = read_configured_runbook,
                    runbook_origin: Literal["gcs", "synthetic"] = "gcs") -> FastAPI:
    return create_app(
        Path(os.environ.get("ENTERPRISEOPS_EVIDENCE_DB", DEFAULT_DATABASE)),
        summary_provider=SummaryProvider.configured(), summary_cache=configured_cache(),
        encoder=SentenceEncoder(Path(model_dir)) if (model_dir := os.environ.get("ENTERPRISEOPS_EMBEDDING_DIR")) else None,
        approval_dsn=os.environ.get("ENTERPRISEOPS_APPROVALS_DSN"),
        proposal_dsn=os.environ.get("ENTERPRISEOPS_PROPOSALS_DSN"),
        identity=IdentityConfig.from_environment(),
        runbook_sources=runbook_sources, runbook_reader=runbook_reader, runbook_origin=runbook_origin,
        github_sources=configured_sources(os.environ.get(SOURCE_SETTING)) if os.environ.get("ENTERPRISEOPS_APPROVALS_DSN") else None,
    )


app = environment_app(configured_runbooks(os.environ.get("ENTERPRISEOPS_RUNBOOK_SOURCES")))
