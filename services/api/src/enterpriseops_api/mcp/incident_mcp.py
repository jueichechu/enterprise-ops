"""Stateless, read-only MCP endpoint for one assigned incident proposal."""
import json
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from psycopg.types.json import Jsonb

from enterpriseops_api.approvals.approval_api import Credential, _proposal_view, _session, approval_error
from enterpriseops_api.incidents.decision_policy import DecisionStep, decision_context, validate_citations
from enterpriseops_api.retrieval.investigation_search import require_snapshot, search, vector_search
from enterpriseops_api.inference.evidence_summary import release_facts
from enterpriseops_api.incidents.runbook_policy import RunbookBlocked
from enterpriseops_api.simulation.simulator import Fingerprint
from enterpriseops_api.inference.summary_provider import INVESTIGATION_TOOLS

VERSION = "2025-11-25"


async def envelope(request: Request):
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 8192:
            raise approval_error(413, "MCP request is too large.")
        body.extend(chunk)
    try:
        message = json.loads(body)
    except (ValueError, RecursionError):
        raise approval_error(400, "Malformed MCP request.") from None
    if not isinstance(message, dict):
        raise approval_error(400, "Expected one MCP request.")
    return message


def create_incident_mcp_router(dsn, database, provider, runbooks, encoder=None):
    router = APIRouter()

    @router.post("/v1/approval-runs/{run_id}/proposals/{action_id}/mcp/{fingerprint}")
    def rpc(run_id: UUID, action_id: UUID, fingerprint: Fingerprint, message: Annotated[dict, Depends(envelope)], credentials: Credential,
            request: Request, response: Response, step: DecisionStep = 1):
        if "origin" in request.headers:
            raise approval_error(403, "Server-to-server transport required.")
        method, req_id = message.get("method"), message.get("id")
        params = message.get("params", {})
        response.headers["Cache-Control"] = "no-store"
        if message.get("jsonrpc") != "2.0" or not isinstance(params, dict):
            raise approval_error(400, "Invalid MCP envelope.")
        if method != "initialize" and request.headers.get("mcp-protocol-version") != VERSION:
            raise approval_error(400, "Unsupported MCP version.")
        with _session(dsn, run_id, credentials) as (cursor, session):
            view = _proposal_view(cursor, session, action_id)
            if fingerprint != view.fingerprint:
                raise approval_error(409, "The proposal changed.")
            row = cursor.execute("""SELECT summary,evidence_hash,call_id,tool_result,decision_limit,started_at FROM enterpriseops_workflow.evidence_summary_calls
                WHERE (tenant_id,environment,run_id,action_id,fingerprint,principal_id,provider,target)
                  =(%s,%s,%s,%s,%s,%s,%s,%s) AND decision_step=%s AND enabled AND state='completed' AND purpose='tool_choice' FOR UPDATE""",
                (*session.scope.key, action_id, fingerprint, session.principal_id, provider.mode, provider.target, step)).fetchone()
            if not row or row[0] not in INVESTIGATION_TOOLS:
                raise approval_error(404, "No assigned tool read.")
            if row[4] > 1:
                decision_context(cursor, session, view, provider, row[1], step, row[4], runbooks,
                                 continuing=method == "tools/call" and row[3] is None, started_at=row[5])
            if method == "notifications/initialized" and "id" not in message:
                return Response(status_code=202, headers={"Cache-Control": "no-store"})
            if type(req_id) not in (str, int):
                raise approval_error(400, "Invalid MCP request ID.")
            if method == "initialize":
                result = {"protocolVersion": VERSION, "capabilities": {"tools": {}},
                          "serverInfo": {"name": "enterpriseops-incident", "version": "1"}}
            elif method == "tools/list":
                result = {"tools": [{"name": row[0], "description": INVESTIGATION_TOOLS[row[0]],
                                     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}}]}
            elif method == "tools/call":
                if params.get("name") != row[0] or params.get("arguments", {}) != {}:
                    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Invalid assigned tool or arguments."}}
                record, facts, digest = release_facts(database, session.scope, view.proposal)
                if row[1] != digest:
                    raise approval_error(409, "The selected evidence changed.")
                observation = row[3]
                if observation is not None and row[0] == "read_history":
                    validate_citations(cursor, session.scope, action_id, observation["citations"])
                if observation is None:
                    refs = view.proposal.evidence_refs
                    if row[0] == "read_history":
                        require_snapshot(cursor, session.scope, action_id)
                        query = facts["change"][:300]
                        hits = (vector_search(cursor, session.scope, action_id, query, encoder) if encoder
                                else search(cursor, session.scope, action_id, query))
                        citations = [{"source_ref": h.source_ref, "source_version": h.source_version}
                                     for h in hits]
                        observation = {"verified": True, "fingerprint": fingerprint, "citations": citations,
                                       "method": "vector" if encoder else "lexical"}
                    else:
                        try:
                            if row[0] == "read_release":
                                ref = record.sourceRecordId
                            else:
                                runbooks.verify(session.scope, refs)
                                ref = next((r for r in refs if r.startswith("runbook-sha256/")), None)
                        except RunbookBlocked:
                            ref = None
                        observation = {"verified": bool(ref and ref in refs), "reference": ref, "fingerprint": fingerprint}
                    cursor.execute("UPDATE enterpriseops_workflow.evidence_summary_calls SET tool_result=%s WHERE call_id=%s",
                                   (Jsonb(observation), row[2]))
                result = {"isError": not observation["verified"], "content": [{"type": "text", "text": json.dumps(observation)}]}
            else:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "Unknown method."}}
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    return router
