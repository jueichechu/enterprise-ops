"""Bounded A2A 1.0 JSON-RPC interface for delegated incident observations."""
import asyncio
import hmac
import json
import os
import re
from uuid import UUID

import httpx
import psycopg
from a2a.types import Artifact, GetTaskRequest, Role, SendMessageRequest, SendMessageResponse, Task, TaskState, TaskStatus
from a2a.helpers.proto_helpers import new_data_part
from google.protobuf.json_format import MessageToDict, ParseDict, ParseError
from langsmith import tracing_context
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from enterpriseops_shared.cloud_identity import runtime_auth
from enterpriseops_shared.tracing import configure, lifespan, span, trace as otel_trace
from enterpriseops_incident.incident_runtime import advance, validate_origin


STATES = {
    "submitted": TaskState.TASK_STATE_SUBMITTED,
    "awaiting_review": TaskState.TASK_STATE_INPUT_REQUIRED,
    "awaiting_worker": TaskState.TASK_STATE_WORKING,
    "resolved": TaskState.TASK_STATE_COMPLETED,
    "escalated": TaskState.TASK_STATE_FAILED,
    "stopped": TaskState.TASK_STATE_REJECTED,
}


def from_environment():
    configure("enterpriseops-incident")
    origin = os.environ["ENTERPRISEOPS_API_URL"]
    validate_origin(origin)
    runtime_auth(origin)
    dsn = os.environ["ENTERPRISEOPS_INCIDENT_CHECKPOINT_DSN"]
    service_key = os.environ["ENTERPRISEOPS_SPECIALIST_KEY"]
    if not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", service_key):
        raise ValueError("Configure a random service key with at least 32 bytes of entropy.")

    async def rpc(request: Request):
        supplied = request.headers.get("x-enterpriseops-service", "").encode()
        bearer = re.fullmatch(r"Bearer ([A-Za-z0-9_-]{43})", request.headers.get("authorization", ""))
        if not hmac.compare_digest(supplied, service_key.encode()) or not bearer:
            return JSONResponse({"detail": "Unauthorized"}, 401, headers={"Cache-Control": "no-store"})
        if request.headers.get("A2A-Version", "1.0") != "1.0":
            return JSONResponse({"detail": "This endpoint supports A2A 1.0."}, 400)
        rpc_id = None

        def reply(key, value):
            return JSONResponse({"jsonrpc": "2.0", "id": rpc_id, key: value}, headers={"Cache-Control": "no-store"})

        try:
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > 8192:
                    return JSONResponse({"detail": "Request too large"}, 413)
                body.extend(chunk)
            envelope = json.loads(body)
            if not isinstance(envelope, dict) or envelope.get("jsonrpc") != "2.0":
                raise ValueError
            rpc_id = envelope["id"]
            if isinstance(rpc_id, bool) or not isinstance(rpc_id, (str, int)):
                raise ValueError
            run_id = request.path_params["run_id"]
            method = envelope["method"]
            if method == "SendMessage":
                params = ParseDict(envelope["params"], SendMessageRequest())
                msg = params.message
                if (params.tenant or msg.role != Role.ROLE_USER or msg.context_id != str(run_id)
                        or len(msg.parts) != 1 or msg.parts[0].text != "advance" or msg.task_id):
                    raise ValueError
                child_id = UUID(msg.metadata.fields["childId"].string_value)
            elif method == "GetTask":
                params = ParseDict(envelope["params"], GetTaskRequest())
                if params.tenant:
                    raise ValueError
                child_id = UUID(params.id)
            else:
                return reply("error", {"code": -32601, "message": "Unsupported method."})
            token = bearer[1]
            async with httpx.AsyncClient(base_url=origin, auth=runtime_auth(origin), trust_env=False, follow_redirects=False, timeout=8) as api:
                receipt = (await api.get(f"/v1/approval-runs/{run_id}/incident-delegations/{child_id}",
                                         headers={"Authorization": "Bearer " + token})).raise_for_status().json()
            if str(child_id) != receipt["child_id"] or str(run_id) != receipt["run_id"]:
                raise ValueError
            with span("incident.observe" if method == "SendMessage" else "incident.recover", otel_trace.SpanKind.SERVER,
                      parent=request.headers.get("traceparent", "")), tracing_context(enabled=False):
                trace = await asyncio.to_thread(advance, origin, token, dsn, run_id, UUID(receipt["action_id"]),
                                                UUID(receipt["operation_id"]), child_id=child_id,
                                                inspect_only=method == "GetTask")
            task = Task(id=str(child_id), context_id=str(run_id), status=TaskStatus(state=STATES[trace["status"]]),
                        artifacts=[Artifact(artifact_id=str(child_id), name="incident_trace", parts=[new_data_part(trace)])])
            return reply("result", MessageToDict(SendMessageResponse(task=task) if method == "SendMessage" else task))
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            return JSONResponse({"detail": "Incident API denied or could not serve this operation."},
                                status if status in (401, 403, 404, 409) else 503, headers={"Cache-Control": "no-store"})
        except (httpx.RequestError, psycopg.Error):
            return JSONResponse({"detail": "Incident observation temporarily unavailable."}, 503,
                                headers={"Cache-Control": "no-store"})
        except (ParseError, KeyError, ValueError, TypeError):
            return reply("error", {"code": -32602, "message": "Invalid incident request or stale delegation."})

    return Starlette(lifespan=lifespan, routes=[Route("/runs/{run_id:uuid}/a2a", rpc, methods=["POST"]),
                             Route("/health", lambda request: JSONResponse({"status": "ok"}))])
