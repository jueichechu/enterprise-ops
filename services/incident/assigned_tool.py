"""One model-selected MCP read, using the incident's already scoped API client."""
import json
from uuid import uuid4



def observe_tool(client, path, fingerprint):
    choice = client.post(path + "/tool-choice/" + fingerprint)
    choice.raise_for_status()
    receipt = choice.json()
    if receipt["state"] == "reserved":
        raise ValueError("Tool selection pending. Retry the same operation.")
    name = receipt["selected_tool"]
    if receipt["state"] != "completed" or name not in ("read_release", "read_runbook"):
        return {"verified": False, "reason": "tool_choice_unavailable"}
    endpoint = path + "/mcp/" + fingerprint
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
    result = rpc("tools/call", {"name": name, "arguments": {}})
    part, = result["content"]
    if part["type"] != "text":
        raise ValueError("Unexpected MCP content.")
    observation = json.loads(part["text"])
    ref = observation.get("reference")
    verified = (not result.get("isError") and observation.get("verified") is True
                and observation.get("fingerprint") == fingerprint and isinstance(ref, str) and bool(ref))
    return {"selected_tool": name, "provider": receipt["provider"], "call_id": receipt["call_id"],
            "verified": verified, "reference": ref if verified else None}
