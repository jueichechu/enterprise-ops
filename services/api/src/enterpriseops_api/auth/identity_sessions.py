"""Issue review credentials and discover assigned investigations for verified identities."""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
import re
from secrets import token_urlsafe
from typing import Self
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, Response
import httpx2
import jwt
from jwt.exceptions import InvalidTokenError, PyJWKSetError, PyJWTError
import psycopg
from pydantic import BaseModel, ValidationError

from enterpriseops_api.approvals.approval_api import Credential, approval_error
from enterpriseops_api.simulation.deployments import deployment_incident_ids


@dataclass(frozen=True)
class IdentityConfig:
    issuer: str
    audience: str
    jwks_url: str
    session_issuer_dsn: str

    def __post_init__(self) -> None:
        issuer, keys = urlsplit(self.issuer), urlsplit(self.jwks_url)
        if issuer.scheme != "https" or not issuer.hostname or issuer.username or issuer.query or issuer.fragment:
            raise ValueError("Configure an HTTPS OpenID Connect issuer identifier.")
        loopback = keys.scheme == "http" and keys.hostname in {"127.0.0.1", "localhost", "::1"}
        if not keys.hostname or keys.username or keys.fragment or not (keys.scheme == "https" or loopback):
            raise ValueError("Configure HTTPS signing keys, or a loopback key set for local verification.")
        if not self.audience.strip() or not self.session_issuer_dsn.strip():
            raise ValueError("Configure the identity audience and session issuer database role.")

    @classmethod
    def from_environment(cls) -> Self | None:
        settings = [os.environ.get(name, "") for name in (
            "ENTERPRISEOPS_OIDC_ISSUER", "ENTERPRISEOPS_OIDC_AUDIENCE",
            "ENTERPRISEOPS_OIDC_JWKS_URL", "ENTERPRISEOPS_SESSION_ISSUER_DSN",
        )]
        if not any(settings):
            return None
        if not all(settings):
            raise ValueError("The identity issuer, audience, signing keys and session issuer DSN must be configured together.")
        return cls(*settings)


@dataclass(frozen=True)
class VerifiedIdentity:
    issuer: str
    subject: str
    expires_at: datetime


class IdentityUnavailable(RuntimeError):
    """The configured signing keys could not be loaded."""


class RemoteKeySet(jwt.PyJWKClient):
    def fetch_data(self) -> jwt.PyJWKSet:
        try:
            with httpx2.Client(trust_env=False, timeout=3.0, follow_redirects=False) as client:
                with client.stream("GET", self.uri, headers={"Accept": "application/json"}) as response:
                    response.raise_for_status()
                    body = bytearray()
                    for chunk in response.iter_bytes(chunk_size=8192):
                        body.extend(chunk)
                        if len(body) > 65_536:
                            raise IdentityUnavailable("The signing key response is too large.")
                    payload = json.loads(body)
            if not isinstance(payload, dict) or not isinstance(payload.get("keys"), list):
                raise IdentityUnavailable("The signing key response is invalid.")
            return jwt.PyJWKSet.from_dict(payload)
        except (httpx2.HTTPError, PyJWTError, TypeError, ValueError):
            raise IdentityUnavailable("Could not read the configured identity signing keys.") from None


class IdentityVerifier:
    def __init__(self, issuer: str, audience: str, jwks_url: str, *, authorized_party: str | None = None) -> None:
        self.issuer = issuer
        self.audience = audience
        self.authorized_party = audience if authorized_party is None else authorized_party
        self.keys = RemoteKeySet(jwks_url)

    def verify(self, token: str) -> VerifiedIdentity:
        if len(token) > 16_384:
            raise InvalidTokenError("Identity token is too large.")
        header = jwt.get_unverified_header(token)
        kid = header.get("kid")
        if header.get("alg") != "RS256" or header.get("typ", "JWT") != "JWT" or not isinstance(kid, str) or not kid:
            raise InvalidTokenError("Unsupported identity token header.")

        signing_key = self.keys.get_signing_key(kid)
        if signing_key.algorithm_name != "RS256":
            raise InvalidTokenError("Unsupported identity signing key.")
        claims = jwt.decode(
            token, signing_key, algorithms=["RS256"], issuer=self.issuer, audience=self.audience,
            options={"require": ["iss", "sub", "aud", "iat", "exp"], "enforce_minimum_key_length": True},
        )
        audience = claims["aud"]
        if audience not in (self.audience, [self.audience]) or (
            claims.get("azp", self.authorized_party) != self.authorized_party
        ):
            raise InvalidTokenError("Unexpected identity token audience.")
        subject, issued, expires = claims["sub"], claims["iat"], claims["exp"]
        if not isinstance(subject, str) or not (
            subject.strip() and subject.isascii() and subject.isprintable() and len(subject) <= 255
        ):
            raise InvalidTokenError("Invalid identity token subject.")
        if type(issued) is not int or type(expires) is not int or expires <= issued:
            raise InvalidTokenError("Invalid identity token lifetime.")
        try:
            expires_at = datetime.fromtimestamp(expires, timezone.utc)
        except (OverflowError, OSError, ValueError):
            raise InvalidTokenError("Invalid identity token expiration.") from None
        return VerifiedIdentity(self.issuer, subject, expires_at)


class IssuedReviewSession(BaseModel):
    token: str
    expires_at: datetime


class AssignmentKey(BaseModel):
    run_id: UUID
    action_id: UUID


class InvestigationAssignment(AssignmentKey):
    tenant_id: str
    environment: str
    service_id: str
    incident_id: str | None


class InvestigationPage(BaseModel):
    assignments: list[InvestigationAssignment]
    next_after: AssignmentKey | None = None


def investigation_session_digest(credentials: Credential) -> bytes:
    if credentials is None or not re.fullmatch(r"[A-Za-z0-9_-]{43}", credentials.credentials):
        raise approval_error(401, "A valid investigation session is required.")
    return sha256(credentials.credentials.encode()).digest()


def create_identity_session_router(config: IdentityConfig) -> APIRouter:
    router = APIRouter()
    verifier = IdentityVerifier(config.issuer, config.audience, config.jwks_url)

    def verified_identity(credentials: Credential) -> VerifiedIdentity:
        if credentials is None:
            raise approval_error(401, "A valid identity token is required.")
        try:
            return verifier.verify(credentials.credentials)
        except (IdentityUnavailable, PyJWKSetError):
            raise approval_error(503, "The identity provider is unavailable.") from None
        except (PyJWTError, OverflowError, ValueError, TypeError):
            raise approval_error(401, "A valid identity token is required.") from None

    @contextmanager
    def session_store():
        try:
            with psycopg.connect(config.session_issuer_dsn, connect_timeout=5) as connection:
                connection.execute("SET LOCAL statement_timeout = '5s'")
                yield connection
        except psycopg.Error:
            raise approval_error(503, "The session store is unavailable.") from None

    def issued(response: Response, token: str, expires_at: datetime) -> IssuedReviewSession:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        return IssuedReviewSession(token=token, expires_at=expires_at)

    @router.post("/v1/approval-runs/{run_id}/sessions", status_code=201, operation_id="issueRunReviewSession")
    def issue_session(run_id: UUID, credentials: Credential, response: Response) -> IssuedReviewSession:
        identity = verified_identity(credentials)
        token = token_urlsafe(32)
        with session_store() as connection:
            expires_at, = connection.execute(
                "SELECT enterpriseops_workflow.issue_identity_review_session(%s, %s, %s, %s, %s)",
                (identity.issuer, identity.subject, run_id, sha256(token.encode()).digest(), identity.expires_at),
            ).fetchone()
        if expires_at is None:
            raise approval_error(403, "The identity cannot open a review session for this run.")
        return issued(response, token, expires_at)

    @router.post("/v1/investigation-sessions", status_code=201, operation_id="issueInvestigationSession")
    def issue_investigation_session(credentials: Credential, response: Response) -> IssuedReviewSession:
        identity = verified_identity(credentials)
        token = token_urlsafe(32)
        with session_store() as connection:
            expires_at, = connection.execute(
                "SELECT enterpriseops_workflow.issue_investigation_session(%s, %s, %s, %s)",
                (identity.issuer, identity.subject, sha256(token.encode()).digest(), identity.expires_at),
            ).fetchone()
        if expires_at is None:
            raise approval_error(401, "A valid identity token is required.")
        return issued(response, token, expires_at)

    @router.get("/v1/investigations", operation_id="listAssignedInvestigations")
    def list_investigations(
        credentials: Credential, response: Response, after_run: UUID | None = None, after_action: UUID | None = None,
    ) -> InvestigationPage:
        digest = investigation_session_digest(credentials)
        if (after_run is None) != (after_action is None):
            raise approval_error(400, "Both investigation cursor fields are required.")
        with session_store() as connection:
            records, = connection.execute(
                "SELECT enterpriseops_workflow.list_assigned_investigations(%s, %s, %s)",
                (digest, after_run, after_action),
            ).fetchone()
        if records is None:
            raise approval_error(401, "A valid investigation session is required.")
        assignments = []
        try:
            for record in records[:50]:
                incidents = deployment_incident_ids(record["evidence_refs"])
                assignments.append(InvestigationAssignment(
                    **record, incident_id=next(iter(incidents)) if len(incidents) == 1 else None,
                ))
        except (KeyError, TypeError, ValidationError):
            raise approval_error(503, "The assigned investigations are unavailable.") from None
        next_after = AssignmentKey(run_id=assignments[-1].run_id, action_id=assignments[-1].action_id) if len(records) > 50 else None
        response.headers["Cache-Control"] = "no-store"
        return InvestigationPage(assignments=assignments, next_after=next_after)

    @router.post("/v1/investigations/{run_id}/{action_id}/session", status_code=201, operation_id="openAssignedInvestigation")
    def open_investigation(run_id: UUID, action_id: UUID, credentials: Credential, response: Response) -> IssuedReviewSession:
        digest = investigation_session_digest(credentials)
        token = token_urlsafe(32)
        with session_store() as connection:
            active, expires_at = connection.execute(
                "SELECT * FROM enterpriseops_workflow.open_assigned_investigation(%s, %s, %s, %s)",
                (digest, run_id, action_id, sha256(token.encode()).digest()),
            ).fetchone()
        if not active:
            raise approval_error(401, "A valid investigation session is required.")
        if expires_at is None:
            raise approval_error(404, "The assigned investigation is unavailable.")
        return issued(response, token, expires_at)

    @router.delete("/v1/investigation-sessions/current", status_code=204, operation_id="endInvestigationSession")
    def end_investigation_session(credentials: Credential) -> Response:
        digest = investigation_session_digest(credentials)
        with session_store() as connection:
            connection.execute("SELECT enterpriseops_workflow.end_investigation_session(%s)", (digest,))
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    return router
