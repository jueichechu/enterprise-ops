"""Authorize, reserve and account for a single advisory evidence summary."""
import asyncio
from hashlib import sha256
import json
from uuid import UUID

from fastapi import APIRouter, Response
import httpx2 as httpx
import psycopg
from psycopg.types.json import Jsonb

from .approval_api import Credential, _proposal_view, _session, approval_error
from .deployments import ReleaseEvidenceUnavailable, read_bound_release
from .simulator import Fingerprint
from .summary_provider import parse_response, parse_tool_choice
from .workflow_intake import scoped_transaction


def release_facts(database, scope, proposal):
    try:
        evidence = read_bound_release(database, scope.tenant_id, proposal)
    except ReleaseEvidenceUnavailable:
        raise approval_error(409, "Release evidence cannot be verified.") from None
    if not evidence:
        raise approval_error(409, "Release evidence is missing.")
    facts = {"change": evidence.detail.change, "previous": evidence.detail.previousRelease,
             "deployed": evidence.detail.deployedRelease}
    encoded = json.dumps(facts, sort_keys=True, ensure_ascii=False).encode()
    if len(encoded) > 2048:
        raise approval_error(409, "Release evidence exceeds the summary input limit.")
    digest = sha256(encoded).hexdigest()
    return evidence, facts, digest


def create_summary_router(dsn, database, provider, *, tool_choice=False):
    router = APIRouter()
    purpose = "tool_choice" if tool_choice else "summary"
    route = "tool-choice" if tool_choice else "evidence-summary"
    path = "/v1/approval-runs/{run_id}/proposals/{action_id}/" + route + "/{fingerprint}"

    def access(run_id, action_id, fingerprint, credentials, reserve=False):
        with _session(dsn, run_id, credentials) as (cursor, session):
            view = _proposal_view(cursor, session, action_id)
            if view.fingerprint != fingerprint:
                raise approval_error(409, "The proposal changed.")
            key = (*session.scope.key, action_id, fingerprint, session.principal_id, provider.mode, provider.target)
            row = cursor.execute("""SELECT call_id,state,evidence_hash,summary,usage
                FROM enterpriseops_workflow.evidence_summary_calls
                WHERE (tenant_id,environment,run_id,action_id,fingerprint,principal_id,provider,target)
                     =(%s,%s,%s,%s,%s,%s,%s,%s) AND enabled AND purpose=%s FOR UPDATE""", (*key, purpose)).fetchone()
            if row is None:
                raise approval_error(404, "No assigned summary call.")
            evidence, facts, digest = release_facts(database, session.scope, view.proposal)
            call_id, state, saved_hash, summary, usage = row
            if saved_hash and saved_hash != digest:
                raise approval_error(409, "Release evidence has changed.")
            admitted = reserve and state == "ready"
            if admitted:
                cursor.execute("""UPDATE enterpriseops_workflow.evidence_summary_calls
                    SET state='reserved',evidence_hash=%s,started_at=clock_timestamp() WHERE call_id=%s""", (digest, call_id))
                state = "reserved"
        return session.scope, facts, admitted, {"call_id": str(call_id), "state": state, "provider": provider.mode,
            "target": provider.target, "evidence_ref": evidence.sourceRecordId, "evidence_hash": digest,
            ("selected_tool" if tool_choice else "summary"): summary, "usage": usage, "cost": None}

    @router.get(path)
    def read(run_id: UUID, action_id: UUID, fingerprint: Fingerprint, credentials: Credential, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return access(run_id, action_id, fingerprint, credentials)[3]

    @router.post(path)
    def generate(run_id: UUID, action_id: UUID, fingerprint: Fingerprint, credentials: Credential, response: Response):
        response.headers["Cache-Control"] = "no-store"
        scope, facts, admitted, result = access(run_id, action_id, fingerprint, credentials, reserve=True)
        if not admitted:
            return result
        try:
            body = asyncio.run(provider.choose_tool(facts) if tool_choice else provider.generate(facts))
            parse = parse_tool_choice if tool_choice else parse_response
            summary, usage = parse(body) if isinstance(body, dict) else (None, None)
        except (httpx.HTTPError, TimeoutError, ValueError, KeyError, RecursionError):
            summary, usage = None, None
        # Account for the attempt even when the review session expires during inference.
        try:
            with psycopg.connect(dsn, connect_timeout=5) as connection, scoped_transaction(connection, scope):
                connection.execute("""UPDATE enterpriseops_workflow.evidence_summary_calls
                    SET state=%s,summary=%s,usage=%s,finished_at=clock_timestamp()
                    WHERE call_id=%s AND state='reserved'""",
                    ("completed" if summary else "unavailable", summary, Jsonb(usage) if usage else None, result["call_id"]))
        except psycopg.Error:
            raise approval_error(503, "Summary accounting is unavailable.") from None
        return access(run_id, action_id, fingerprint, credentials)[3]

    return router
