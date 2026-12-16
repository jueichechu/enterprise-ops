"""Loopback-only ADK comparator for the frozen workflow experiments."""
import os

import httpx
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from enterpriseops_supervisor.supervisor import run_delegation
from enterpriseops_shared.readiness import findings


async def compare(request):
    ids = request.path_params
    base = "/v1/approval-runs/{run_id}/proposals/{action_id}".format(**ids)
    operation = ids.get("operation_id") or ids.get("assessment_id")
    headers = {"Authorization": request.headers.get("Authorization", "")}

    async def evaluate():
        async with httpx.AsyncClient(base_url=os.environ["ENTERPRISEOPS_API_URL"], headers=headers,
                                     trust_env=False, timeout=8) as api:
            async def get(path):
                return (await api.get(base + path)).raise_for_status().json()

            if "assessment_id" in ids:
                path = f"/readiness/{operation}/review"
                work = await get(path)
                if work["report"] is not None:
                    return work["report"]
                payload = {"evidence_hash": work["evidence_hash"], "review": findings(work["profile"])}
                return (await api.post(base + path, json=payload)).raise_for_status().json()

            assignment = {"operation_id": str(operation)}
            receipt = (await api.post(base + "/incident-delegations", json=assignment)).raise_for_status().json()
            view = await get("")
            release = await get("/release-evidence")
            book = await get("/runbook")
            if (receipt["fingerprint"] != view["fingerprint"] or book["proposal_fingerprint"] != view["fingerprint"]
                    or release["proposal_fingerprint"] != view["fingerprint"]
                    or book["evidence_reference"] not in view["proposal"]["evidence_refs"]):
                raise ValueError("Changed proposal evidence.")
            search = await api.get(base + "/search", params={"q": release["evidence"]["detail"]["change"], "method": "auto"})
            hits = search.raise_for_status().json()
            refs = [{k: h[k] for k in ("source_ref", "source_version")} for h in hits]
            visible = (await api.post(base + "/search/citations", json=refs)).raise_for_status().json()
            decision, delivery = view["decision"], view["delivery"]
            status, reason = "awaiting_review", "deployment_and_runbook_verified"
            if decision:
                if decision["decision"] == "rejected" or decision["revoked_at"]:
                    status, reason = "stopped", "decision_rejected_or_revoked"
                else:
                    status, reason = "awaiting_worker", "approval_recorded"
                    if delivery and delivery["outcome"] not in ("queued", "processing"):
                        verification = delivery.get("verification") or {}
                        if (delivery["outcome"] == "verified" and verification.get("healthy") is True
                                and verification.get("observed_release") == view["proposal"]["rollback_release"]
                                and verification.get("observed_revision") == view["proposal"]["expected_revision"] + 1):
                            status, reason = "resolved", "simulator_recovery_verified"
                        else:
                            status, reason = "escalated", delivery.get("reason_code") or delivery["outcome"]
            if (await api.post(base + "/incident-delegations", json=assignment)).raise_for_status().json() != receipt:
                raise ValueError("Delegation changed.")
            return {"status": status, "events": [{"reason": reason}], "fingerprint": view["fingerprint"],
                    "release_reference": release["evidence"]["sourceRecordId"], "runbook_reference": book["evidence_reference"],
                    "history": {"method": search.headers["X-Retrieval-Method"], "citations": visible}}

    try:
        result = await run_delegation("baseline", operation, "Inspect the assigned workflow", evaluate)
    except (httpx.HTTPError, ValueError, KeyError):
        return JSONResponse({"detail": "Assessment failed."}, 503)
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


app = Starlette(routes=[
    Route("/health", lambda request: JSONResponse({"status": "ok"})),
    Route("/runs/{run_id:uuid}/actions/{action_id:uuid}/observations/{operation_id:uuid}", compare, methods=["POST"]),
    Route("/runs/{run_id:uuid}/actions/{action_id:uuid}/readiness/{assessment_id:uuid}", compare, methods=["POST"]),
])
