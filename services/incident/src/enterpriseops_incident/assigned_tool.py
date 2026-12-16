"""One checkpointable decision and at most one assigned read per graph turn."""
import json
from uuid import uuid4

READS = {"read_release", "read_runbook", "read_history"}
TERMINALS = {"request_review", "escalate"}
MAX_STEPS = 5


def observe_tool(client, path, fingerprint, step=1):
    if not 1 <= step <= MAX_STEPS:
        raise ValueError("Invalid decision step.")
    suffix = f"{fingerprint}?step={step}"
    # A model selection can take longer than a ledger read. The supervisor still bounds the whole turn.
    receipt = client.post(path + "/tool-choice/" + suffix, timeout=32).raise_for_status().json()
    if receipt["state"] == "reserved":
        raise ValueError("Tool selection pending. Retry the same operation.")
    limit = receipt.get("decision_limit", 1)
    if receipt.get("step", 1) != step or not step <= limit <= MAX_STEPS:
        raise ValueError("Invalid decision allowance.")
    name = receipt["selected_tool"]
    result = {"selected_tool": name, "provider": receipt["provider"], "call_id": receipt["call_id"],
              "step": step, "decision_limit": limit, "usage": receipt["usage"]}
    if receipt["state"] != "completed" or name not in READS | TERMINALS:
        return {**result, "verified": False, "reason": "tool_choice_unavailable"}
    if name in TERMINALS:
        return result
    endpoint = path + "/mcp/" + suffix
    headers = {"Accept": "application/json, text/event-stream"}

    def rpc(method, params):
        request_id = str(uuid4())
        message = {"jsonrpc": "2.0", "method": method, "id": request_id, "params": params}
        reply = client.post(endpoint, json=message, headers=headers).raise_for_status().json()
        if reply.get("id") != request_id or reply.get("jsonrpc") != "2.0" or "result" not in reply:
            raise ValueError("Invalid MCP response.")
        return reply["result"]

    version = "2025-11-25"
    init = rpc("initialize", {"protocolVersion": version, "capabilities": {},
                              "clientInfo": {"name": "enterpriseops-incident", "version": "1"}})
    if init.get("protocolVersion") != version or "tools" not in init.get("capabilities", {}):
        raise ValueError("Unsupported MCP server.")
    headers["MCP-Protocol-Version"] = version
    client.post(endpoint, json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=headers).raise_for_status()
    response = rpc("tools/call", {"name": name, "arguments": {}})
    part, = response["content"]
    if part["type"] != "text":
        raise ValueError("Unexpected MCP content.")
    observation = json.loads(part["text"])
    verified = (not response.get("isError") and observation.get("verified") is True
                and observation.get("fingerprint") == fingerprint)
    if name == "read_history":
        citations = observation.get("citations")
        if (not verified or not isinstance(citations, list) or len(citations) > 5
                or observation.get("method") not in ("vector", "lexical")):
            return {**result, "verified": False}
        return {**result, "verified": True, "matches": len(citations),
                "history": {"method": observation["method"], "citations": citations}}
    ref = observation.get("reference")
    verified = verified and isinstance(ref, str) and bool(ref)
    return {**result, "verified": verified, "reference": ref if verified else None}
