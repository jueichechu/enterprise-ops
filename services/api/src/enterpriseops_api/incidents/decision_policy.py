"""Server-owned decision history. Never accept evidence or tool permissions from the model."""
from datetime import datetime, timezone
from typing import Annotated

from fastapi import Query
from psycopg.types.json import Jsonb

from enterpriseops_api.approvals.approval_api import approval_error
from enterpriseops_api.retrieval.investigation_search import require_snapshot
from enterpriseops_api.incidents.runbook_policy import RunbookBlocked
from enterpriseops_api.inference.summary_provider import INVESTIGATION_TOOLS

DecisionStep = Annotated[int, Query(ge=1, le=5)]
MAX_TOKENS = 8192
MAX_SECONDS = 40
# Leave room for the bounded serialized request, provider overhead and output.
NEXT_CALL_ALLOWANCE = 4096 + 512 + 192


def validate_citations(cursor, scope, action_id, citations):
    require_snapshot(cursor, scope, action_id)
    count, = cursor.execute("""SELECT count(*) FROM enterpriseops_workflow.investigation_sources AS s
        JOIN jsonb_to_recordset(%s) AS requested(source_ref text,source_version text)
        USING (source_ref,source_version)
        WHERE (s.tenant_id,s.environment,s.run_id,s.action_id)=(%s,%s,%s,%s)""",
        (Jsonb(citations), *scope.key, action_id)).fetchone()
    if count != len(citations):
        raise approval_error(409, "Historical evidence changed.")


def decision_context(cursor, session, view, provider, digest, step, limit, runbooks, *,
                     continuing, started_at=None):
    """Reconstruct a contiguous, authorized prefix from immutable tool receipts."""
    proposal = view.proposal
    rows = cursor.execute("""SELECT summary,tool_result,usage,started_at
        FROM enterpriseops_workflow.evidence_summary_calls
        WHERE (tenant_id,environment,run_id,action_id,fingerprint,principal_id,provider,target)
            =(%s,%s,%s,%s,%s,%s,%s,%s)
        AND enabled AND purpose='tool_choice' AND state='completed' AND evidence_hash=%s
        AND decision_limit=%s AND decision_step < %s ORDER BY decision_step FOR SHARE""",
        (*session.scope.key, proposal.action_id, view.fingerprint, session.principal_id,
         provider.mode, provider.target, digest, limit, step)).fetchall()
    if len(rows) != step - 1:
        raise approval_error(409, "A preceding decision is missing or unavailable.")
    observations = []
    tokens = 0
    for name, result, usage, _ in rows:
        if (name not in INVESTIGATION_TOOLS or not result or result.get("verified") is not True
                or result["fingerprint"] != view.fingerprint or any(o["tool"] == name for o in observations)):
            raise approval_error(409, "A verified tool result is required.")
        observation = {"tool": name, "verified": True}
        if name == "read_history":
            validate_citations(cursor, session.scope, proposal.action_id, result["citations"])
            observation["matches"] = len(result["citations"])
        elif result["reference"] not in proposal.evidence_refs:
            raise approval_error(409, "Tool evidence is no longer assigned.")
        elif continuing and name == "read_runbook":
            try:
                runbooks.verify(session.scope, proposal.evidence_refs)
            except RunbookBlocked:
                raise approval_error(409, "The assigned runbook changed.") from None
        observations.append(observation)
        tokens += usage["totalTokenCount"]
    if continuing:
        now = datetime.now(timezone.utc)
        if view.decision or proposal.expires_at <= now:
            raise approval_error(409, "This proposal is no longer open.")
        start = rows[0][3] if rows else started_at
        if start and (now - start).total_seconds() >= MAX_SECONDS:
            raise approval_error(409, "Investigation time limit reached.")
        if started_at is None and tokens + NEXT_CALL_ALLOWANCE > MAX_TOKENS:
            raise approval_error(409, "Investigation token limit reached.")
    return observations, tokens
