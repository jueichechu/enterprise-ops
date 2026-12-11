"""Private, single-observation HTTP entry point for the incident supervisor."""
from argparse import Namespace
import asyncio
import os
import re

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from supervisor import outbound_auth, run, validate_origin


def from_environment():
    specialist = os.environ["ENTERPRISEOPS_SPECIALIST_URL"]
    validate_origin(specialist)
    validate_origin(os.environ["ENTERPRISEOPS_API_URL"])
    outbound_auth(specialist)
    outbound_auth(os.environ["ENTERPRISEOPS_API_URL"])
    if not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", os.environ.get("ENTERPRISEOPS_SPECIALIST_KEY", "")):
        raise ValueError("Configure the specialist service key.")

    async def observe(request: Request):
        headers = {"Cache-Control": "no-store"}
        bearer = re.fullmatch(r"Bearer ([A-Za-z0-9_-]{43})", request.headers.get("Authorization", ""))
        if not bearer:
            return JSONResponse({"detail": "A scoped run session is required."}, 401, headers=headers)
        args = Namespace(**request.path_params, specialist_url=specialist, runtime_python=None)
        try:
            result = await asyncio.wait_for(run(args, token=bearer[1]), timeout=50)
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            return JSONResponse({"detail": "Incident observation unavailable."},
                                status if status in (401, 403, 404, 409) else 503, headers=headers)
        except (ValueError, KeyError, httpx.RequestError, TimeoutError):
            return JSONResponse({"detail": "Could not confirm incident observation."}, 503, headers=headers)
        return JSONResponse(result, headers=headers)

    return Starlette(routes=[
        Route("/runs/{run_id:uuid}/actions/{action_id:uuid}/observations/{operation_id:uuid}", observe, methods=["POST"]),
        Route("/health", lambda request: JSONResponse({"status": "ok"})),
    ])
