"""Authorize, reserve and account for a single advisory evidence summary."""
import asyncio
from dataclasses import dataclass
from hashlib import sha256
import json
from uuid import UUID

from fastapi import APIRouter, Response
import httpx2 as httpx
import psycopg
from psycopg.types.json import Jsonb

from enterpriseops_api.approvals.approval_api import Credential, _proposal_view, _session, approval_error
from enterpriseops_api.incidents.decision_policy import DecisionStep, MAX_TOKENS, decision_context
from enterpriseops_api.simulation.deployments import ReleaseEvidenceUnavailable, read_bound_release
from enterpriseops_api.simulation.simulator import Fingerprint
from enterpriseops_api.inference.summary_cache import context_key, lookup, remember
from enterpriseops_api.inference.summary_provider import READ_TOOLS, available_choices, parse_response, parse_tool_choice
from enterpriseops_api.workflows.workflow_intake import RunScope, scoped_transaction


@dataclass(frozen=True)
class SummaryAccess:
    scope: RunScope
    facts: dict
    admitted: bool
    cache_key: str | None
    receipt: dict
    observations: list | None
    tokens: int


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


def create_summary_router(dsn, database, provider, *, tool_choice=False, cache=None, runbooks=None):
    router = APIRouter()
    purpose = "tool_choice" if tool_choice else "summary"
    route = "tool-choice" if tool_choice else "evidence-summary"
    path = "/v1/approval-runs/{run_id}/proposals/{action_id}/" + route + "/{fingerprint}"

    def access(run_id, action_id, fingerprint, credentials, step, reserve=False):
        with _session(dsn, run_id, credentials) as (cursor, session):
            view = _proposal_view(cursor, session, action_id)
            if view.fingerprint != fingerprint:
                raise approval_error(409, "The proposal changed.")
            key = (*session.scope.key, action_id, fingerprint, session.principal_id, provider.mode, provider.target)
            row = cursor.execute("""SELECT call_id,state,evidence_hash,summary,usage,reuse_group,context_key,reused_from,decision_limit,started_at
                FROM enterpriseops_workflow.evidence_summary_calls
                WHERE (tenant_id,environment,run_id,action_id,fingerprint,principal_id,provider,target)
                     =(%s,%s,%s,%s,%s,%s,%s,%s) AND enabled AND purpose=%s AND decision_step=%s FOR UPDATE""", (*key, purpose, step)).fetchone()
            if row is None:
                raise approval_error(404, "No assigned summary call.")
            evidence, facts, digest = release_facts(database, session.scope, view.proposal)
            call_id, state, saved_hash, summary, usage, group, saved_key, reused, limit, started_at = row
            if saved_hash and saved_hash != digest:
                raise approval_error(409, "Release evidence has changed.")
            cache_key = None
            if group and not tool_choice:
                cache_key = context_key(session.scope, session.principal_id, group, evidence, provider, facts)
            if saved_key and saved_key != cache_key:
                raise approval_error(409, "Summary context changed.")
            admitted = reserve and state == "ready"
            observations, tokens = None, 0
            if tool_choice and limit > 1:
                observations, tokens = decision_context(cursor, session, view, provider, digest, step, limit,
                                                        runbooks, continuing=admitted or (reserve and state == "reserved"),
                                                        started_at=started_at)
            candidate = reused
            if admitted and cache_key and cache is not None:
                candidate = lookup(cache, cache_key)
            if candidate and cache_key and candidate != call_id:
                prior = cursor.execute("""SELECT summary FROM enterpriseops_workflow.evidence_summary_calls
                    WHERE (tenant_id,environment,run_id,principal_id,reuse_group,context_key,evidence_hash,call_id)
                        =(%s,%s,%s,%s,%s,%s,%s,%s)
                    AND enabled AND purpose='summary' AND state='completed' AND reused_from IS NULL
                    AND summary IS NOT NULL AND provider=%s AND target=%s
                    AND (%s OR finished_at > clock_timestamp() - interval '5 minutes') FOR SHARE""",
                    (*session.scope.key, session.principal_id, group, cache_key, digest, candidate,
                     provider.mode, provider.target, reused is not None)).fetchone()
                if prior:
                    summary, = prior
                    if admitted:
                        cursor.execute("""UPDATE enterpriseops_workflow.evidence_summary_calls
                            SET state='completed', evidence_hash=%s, context_key=%s, reused_from=%s,
                                finished_at=clock_timestamp() WHERE call_id=%s""", (digest, cache_key, candidate, call_id))
                        state, reused, admitted = "completed", candidate, False
                elif reused:
                    raise approval_error(409, "The original summary grant is unavailable.")
            if admitted:
                cursor.execute("""UPDATE enterpriseops_workflow.evidence_summary_calls
                    SET state='reserved',evidence_hash=%s,context_key=%s,started_at=clock_timestamp() WHERE call_id=%s""",
                    (digest, cache_key, call_id))
                state = "reserved"
        receipt = {
            "call_id": str(call_id), "state": state, "provider": provider.mode, "target": provider.target,
            "evidence_ref": evidence.sourceRecordId, "evidence_hash": digest,
            ("selected_tool" if tool_choice else "summary"): summary, "usage": usage, "cost": None,
        }
        if tool_choice:
            receipt.update(step=step, decision_limit=limit)
        else:
            receipt["reused_from"] = str(reused) if reused else None
        return SummaryAccess(session.scope, facts, admitted, cache_key, receipt, observations, tokens)

    @router.get(path)
    def read(run_id: UUID, action_id: UUID, fingerprint: Fingerprint, credentials: Credential, response: Response,
             step: DecisionStep = 1):
        response.headers["Cache-Control"] = "no-store"
        return access(run_id, action_id, fingerprint, credentials, step).receipt

    @router.post(path)
    def generate(run_id: UUID, action_id: UUID, fingerprint: Fingerprint, credentials: Credential, response: Response,
                 step: DecisionStep = 1):
        response.headers["Cache-Control"] = "no-store"
        grant = access(run_id, action_id, fingerprint, credentials, step, reserve=True)
        if not grant.admitted:
            return grant.receipt
        facts = grant.facts
        try:
            if tool_choice:
                last = step == grant.receipt["decision_limit"]
                if grant.observations is None:
                    allowed = READ_TOOLS
                    body = asyncio.run(provider.choose_tool(facts))
                else:
                    allowed = available_choices(grant.observations, last)
                    body = asyncio.run(provider.choose_tool(facts, observations=grant.observations, last_step=last))
                summary, usage = parse_tool_choice(body, allowed) if isinstance(body, dict) else (None, None)
                if grant.observations is not None:
                    total = (usage or {}).get("totalTokenCount", 0)
                    if not total or grant.tokens + total > MAX_TOKENS:
                        summary = None
            else:
                body = asyncio.run(provider.generate(facts))
                summary, usage = parse_response(body) if isinstance(body, dict) else (None, None)
        except (httpx.HTTPError, TimeoutError, ValueError, KeyError, RecursionError):
            summary, usage = None, None
        # Account for the attempt even when the review session expires during inference.
        try:
            with psycopg.connect(dsn, connect_timeout=5) as connection, scoped_transaction(connection, grant.scope):
                connection.execute("""UPDATE enterpriseops_workflow.evidence_summary_calls
                    SET state=%s,summary=%s,usage=%s,finished_at=clock_timestamp()
                    WHERE call_id=%s AND state='reserved'""",
                    ("completed" if summary else "unavailable", summary, Jsonb(usage) if usage else None, grant.receipt["call_id"]))
        except psycopg.Error:
            raise approval_error(503, "Summary accounting is unavailable.") from None
        final = access(run_id, action_id, fingerprint, credentials, step).receipt
        if summary and grant.cache_key and cache is not None:
            remember(cache, grant.cache_key, UUID(grant.receipt["call_id"]))
        return final

    return router
