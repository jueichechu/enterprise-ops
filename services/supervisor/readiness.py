"""Delegate one authorized aggregate profile to the isolated readiness reviewer."""
import asyncio
import json
import os
from pathlib import Path

import httpx

from workflow_tracing import span
from supervisor import outbound_auth, run_delegation, validate_origin


async def review_assessment(run_id, action_id, assessment_id, token, interpreter):
    origin = os.environ["ENTERPRISEOPS_API_URL"]
    validate_origin(origin)
    path = f"/v1/approval-runs/{run_id}/proposals/{action_id}/readiness/{assessment_id}/review"

    async def review():
        async with httpx.AsyncClient(base_url=origin, auth=outbound_auth(origin),
                                     headers={"Authorization": "Bearer " + token}, timeout=8,
                                     trust_env=False, follow_redirects=False) as client:
            work = (await client.get(path)).raise_for_status().json()
            if (work["run_id"], work["action_id"], work["assessment_id"]) != tuple(map(str, (run_id, action_id, assessment_id))):
                raise ValueError("Readiness assignment mismatch.")
            if work["report"] is not None:
                return work["report"]
            program = Path(__file__).with_name("readiness_review.py")
            if not program.is_file():
                program = Path(__file__).resolve().parents[1] / "api/src/enterpriseops_api/readiness/readiness_review.py"
            env = {k: os.environ[k] for k in ("PATH", "HOME") if k in os.environ}
            env.update(CREWAI_DISABLE_TELEMETRY="true", OTEL_SDK_DISABLED="true", CREWAI_TRACING_ENABLED="false")
            with span("readiness.review"):
                child = await asyncio.create_subprocess_exec(
                    interpreter, str(program), env=env, stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
                try:
                    output, _ = await asyncio.wait_for(child.communicate(json.dumps(work["profile"]).encode()), timeout=30)
                finally:
                    if child.returncode is None:
                        child.kill()
                        await child.wait()
                if child.returncode:
                    raise ValueError("Readiness reviewer did not complete.")
            result = await client.post(path, json={"evidence_hash": work["evidence_hash"], "review": json.loads(output)})
            return result.raise_for_status().json()

    return await run_delegation("readiness_supervisor", assessment_id, "Review assigned readiness profile", review)
