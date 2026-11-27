from pathlib import Path
import os
import sqlite3
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Path as PathParam, Response

from .approval_api import create_approval_router
from .deployments import check_store, read_deployment
from .identity_sessions import IdentityConfig, create_identity_session_router
from .models import DeploymentEvidence

DEFAULT_DATABASE = Path(__file__).resolve().parents[1] / ".data" / "evidence.sqlite3"

CustomerId = Annotated[str, PathParam(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=64)]
IncidentId = Annotated[str, PathParam(pattern=r"^INC-[0-9]{1,12}$", max_length=16)]


def create_app(
    database: Path, *, approval_dsn: str | None = None, identity: IdentityConfig | None = None,
) -> FastAPI:
    app = FastAPI(title="EnterpriseOps evidence service", version="1.0.0")
    if approval_dsn:
        app.include_router(create_approval_router(approval_dsn))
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


app = create_app(
    Path(os.environ.get("ENTERPRISEOPS_EVIDENCE_DB", DEFAULT_DATABASE)),
    approval_dsn=os.environ.get("ENTERPRISEOPS_APPROVALS_DSN"),
    identity=IdentityConfig.from_environment(),
)
