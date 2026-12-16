"""Run assigned incident observations and readiness reviews through the private supervisor."""
from argparse import Namespace
import asyncio
import os
import re

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from enterpriseops_shared.tracing import configure, lifespan, span, trace
from enterpriseops_supervisor.readiness import review_assessment
from enterpriseops_supervisor.supervisor import outbound_auth, run, validate_origin


def from_environment():
    configure("enterpriseops-supervisor")
    specialist = os.environ.get("ENTERPRISEOPS_SPECIALIST_URL")
    reviewer = os.environ.get("ENTERPRISEOPS_READINESS_PYTHON")
    if not specialist and not reviewer:
        raise ValueError("Configure an incident specialist or readiness reviewer.")
    validate_origin(os.environ["ENTERPRISEOPS_API_URL"])
    outbound_auth(os.environ["ENTERPRISEOPS_API_URL"])
    if specialist:
        validate_origin(specialist)
        outbound_auth(specialist)
        if not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", os.environ.get("ENTERPRISEOPS_SPECIALIST_KEY", "")):
            raise ValueError("Configure the specialist service key.")

    async def dispatch(request: Request):
        headers = {"Cache-Control": "no-store"}
        bearer = re.fullmatch(r"Bearer ([A-Za-z0-9_-]{43})", request.headers.get("Authorization", ""))
        if not bearer:
            return JSONResponse({"detail": "A scoped run session is required."}, 401, headers=headers)
        try:
            if "assessment_id" in request.path_params:
                operation = review_assessment(**request.path_params, token=bearer[1], interpreter=reviewer)
            else:
                args = Namespace(**request.path_params, specialist_url=specialist, runtime_python=None)
                operation = run(args, token=bearer[1])
            name = "supervisor.readiness" if "assessment_id" in request.path_params else "supervisor.incident"
            with span(name, trace.SpanKind.SERVER) as active:
                result = await asyncio.wait_for(operation, timeout=50)
                active.set_attribute("workflow.run_id", str(request.path_params["run_id"]))
                operation_id = request.path_params.get("operation_id") or request.path_params["assessment_id"]
                active.set_attribute("workflow.operation_id", str(operation_id))
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            return JSONResponse({"detail": "Assigned operation unavailable."},
                                status if status in (401, 403, 404, 409) else 503, headers=headers)
        except (ValueError, KeyError, OSError, httpx.RequestError):
            return JSONResponse({"detail": "Could not confirm the assigned operation."}, 503, headers=headers)
        return JSONResponse(result, headers=headers)

    routes = [Route("/health", lambda request: JSONResponse({"status": "ok"}))]
    if specialist:
        routes.append(Route("/runs/{run_id:uuid}/actions/{action_id:uuid}/observations/{operation_id:uuid}",
                            dispatch, methods=["POST"]))
    if reviewer:
        routes.append(Route("/runs/{run_id:uuid}/actions/{action_id:uuid}/readiness/{assessment_id:uuid}",
                            dispatch, methods=["POST"]))
    return Starlette(lifespan=lifespan, routes=routes)
