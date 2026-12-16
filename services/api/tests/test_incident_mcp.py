import asyncio
import json
import os
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import psycopg
import httpx2 as httpx

from enterpriseops_api.main import create_app
from enterpriseops_api.simulation.seed import seed
from enterpriseops_api.inference.summary_provider import parse_tool_choice, SummaryProvider
from enterpriseops_demo.__main__ import provision, temporary_database
from enterpriseops_demo.incident_graph import observer_session, session_token
from enterpriseops_demo.runbooks import demo_policy


class ChoiceTest(unittest.TestCase):
    def test_explicit_global_endpoint(self):
        target = "projects/example-ops-dev/locations/global/publishers/google/models/gemini-3.1-flash-lite"
        with patch.dict(os.environ, ENTERPRISEOPS_SUMMARY_PROVIDER="vertex", ENTERPRISEOPS_SUMMARY_TARGET=target):
            provider = SummaryProvider.configured()
        def reply(request):
            if request.url.host == "metadata.google.internal":
                return httpx.Response(200, json={"access_token": "fixture-token"}, headers={"Metadata-Flavor": "Google"})
            self.assertEqual(str(request.url), "https://aiplatform.googleapis.com/v1/" + target + ":generateContent")
            return httpx.Response(200, json={})
        client = httpx.AsyncClient(transport=httpx.MockTransport(reply))
        with patch("enterpriseops_api.inference.summary_provider.httpx.AsyncClient", return_value=client):
            asyncio.run(provider.choose_tool({"change": "fixture"}))

    def test_vertex_request_and_strict_selection(self):
        async def reply(_, payload):
            names = payload["toolConfig"]["functionCallingConfig"]["allowedFunctionNames"]
            self.assertEqual(names, [d["name"] for d in payload["tools"][0]["functionDeclarations"]])
            self.assertEqual(set(names), {"read_release", "read_runbook"})
            self.assertEqual(payload["generationConfig"]["candidateCount"], 1)
            return {"candidates": [{"finishReason": "STOP", "content": {"parts": [
                {"functionCall": {"name": "read_release", "args": {}}}]}}], "usageMetadata": {"totalTokenCount": 21}}

        with patch.object(SummaryProvider, "request", reply):
            body = asyncio.run(SummaryProvider("vertex", "test").choose_tool({"change": "fixture"}))
        self.assertEqual(parse_tool_choice(body), ("read_release", {"totalTokenCount": 21}))
        for call in ({"name": "approve"}, {"name": "read_runbook", "args": {"tenant": "other"}}):
            body["candidates"][0]["content"]["parts"] = [{"functionCall": call}]
            self.assertEqual(parse_tool_choice(body), (None, {"totalTokenCount": 21}))


@unittest.skipUnless(which("pg_ctl") and which("initdb") and os.geteuid() != 0, "requires local PostgreSQL")
class MCPAuthorizationTest(unittest.TestCase):
    def test_scoped_choice_read_replay_and_revocation(self):
        with TemporaryDirectory(dir="/tmp") as temp, temporary_database(Path(temp)) as dsn:
            north, south = provision(dsn)
            ledger = Path(temp) / "evidence.sqlite3"
            seed(ledger)
            policy = demo_policy()
            with TestClient(create_app(ledger, approval_dsn=dsn("demo_review"), runbook_sources=policy.sources,
                                       runbook_reader=policy.reader, summary_provider=SummaryProvider("synthetic","fixture-v1"))) as client:
                headers = {"Authorization": "Bearer " + observer_session(north, dsn, supervised=True, fixture_tool=True),
                           "MCP-Protocol-Version": "2025-11-25"}
                path = f"/v1/approval-runs/{north.scope.run_id}/proposals/{north.action_id}"
                fingerprint = client.get(path, headers=headers).json()["fingerprint"]
                plan = f"{path}/tool-choice/{fingerprint}"
                mcp = f"{path}/mcp/{fingerprint}"
                def rpc(method, params, auth=headers):
                    return client.post(mcp, headers=auth, json={"jsonrpc":"2.0", "id":1, "method":method, "params":params})
                self.assertEqual(rpc("tools/list", {}).status_code, 404)
                self.assertEqual(client.post(plan.replace("tool-choice","evidence-summary"), headers=headers).status_code, 404)
                receipt = client.post(plan, headers=headers).json()
                self.assertEqual(client.post(plan, headers=headers).json(), receipt)
                self.assertEqual(receipt["usage"]["totalTokenCount"], 44)
                tool, = rpc("tools/list", {}).json()["result"]["tools"]
                self.assertEqual(tool["name"], receipt["selected_tool"])
                for params in ({"name":"read_runbook"}, {"name":"read_release","arguments":{"tenant":"other"}}, {"name":"execute"}):
                    self.assertEqual(rpc("tools/call", params).json()["error"]["code"], -32602)
                obs = rpc("tools/call", {"name":"read_release"}).json()["result"]
                self.assertEqual(json.loads(obs["content"][0]["text"])["reference"], receipt["evidence_ref"])
                for run, status in ((north, 404), (south, 401)):
                    other = headers | {"Authorization":"Bearer " + session_token(run, dsn, run.scope.tenant_id)}
                    self.assertEqual(rpc("tools/call", {"name":"read_release"}, other).status_code, status)
                with psycopg.connect(dsn("demo_admin")) as admin:
                    admin.execute("UPDATE enterpriseops_workflow.evidence_summary_calls SET enabled=false WHERE call_id=%s",
                                  (receipt["call_id"],))
                self.assertEqual(rpc("tools/call", {"name":"read_release"}).status_code, 404)
