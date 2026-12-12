"""Stateless, read-only MCP endpoint for one assigned incident proposal."""
import json
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from psycopg.types.json import Jsonb

from .approval_api import Credential, _proposal_view, _session, approval_error
from .evidence_summary import release_facts
from .runbook_policy import RunbookBlocked
from .simulator import Fingerprint
from .summary_provider import READ_TOOLS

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


def create_incident_mcp_router(dsn, database, provider, runbooks):
    router = APIRouter()

    @router.post("/v1/approval-runs/{run_id}/proposals/{action_id}/mcp/{fingerprint}")
    def rpc(run_id: UUID, action_id: UUID, fingerprint: Fingerprint, message: Annotated[dict, Depends(envelope)], credentials: Credential,
            request: Request, response: Response):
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
            row = cursor.execute("""SELECT summary,evidence_hash,call_id,tool_result FROM enterpriseops_workflow.evidence_summary_calls
                WHERE (tenant_id,environment,run_id,action_id,fingerprint,principal_id,provider,target)
                  =(%s,%s,%s,%s,%s,%s,%s,%s) AND enabled AND state='completed' AND purpose='tool_choice' FOR UPDATE""",
                (*session.scope.key, action_id, fingerprint, session.principal_id, provider.mode, provider.target)).fetchone()
            if not row or row[0] not in READ_TOOLS:
                raise approval_error(404, "No assigned tool read.")
            if method == "notifications/initialized" and "id" not in message:
                return Response(status_code=202, headers={"Cache-Control": "no-store"})
            if type(req_id) not in (str, int):
                raise approval_error(400, "Invalid MCP request ID.")
            if method == "initialize":
                result = {"protocolVersion": VERSION, "capabilities": {"tools": {}},
                          "serverInfo": {"name": "enterpriseops-incident", "version": "1"}}
            elif method == "tools/list":
                result = {"tools": [{"name": row[0], "description": READ_TOOLS[row[0]],
                                     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}}]}
            elif method == "tools/call":
                if params.get("name") != row[0] or params.get("arguments", {}) != {}:
                    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Invalid assigned tool or arguments."}}
                record, _, digest = release_facts(database, session.scope, view.proposal)
                if row[1] != digest:
                    raise approval_error(409, "The selected evidence changed.")
                observation = row[3]
                if observation is None:
                    try:
                        if row[0] == "read_release":
                            ref = record.sourceRecordId
                        else:
                            refs = view.proposal.evidence_refs
                            runbooks.verify(session.scope, refs)
                            ref = next((r for r in refs if r.startswith("runbook-sha256/")), None)
                    except RunbookBlocked:
                        ref = None
                    observation = {"verified": bool(ref), "reference": ref, "fingerprint": fingerprint}
                    cursor.execute("UPDATE enterpriseops_workflow.evidence_summary_calls SET tool_result=%s WHERE call_id=%s",
                                   (Jsonb(observation), row[2]))
                result = {"isError": not observation["verified"], "content": [{"type": "text", "text": json.dumps(observation)}]}
            else:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "Unknown method."}}
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    return router
