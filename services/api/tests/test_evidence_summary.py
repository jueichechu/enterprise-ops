import asyncio
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
import json
import os
import sqlite3
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx2 as httpx
import psycopg

from enterpriseops_api.main import create_app
from enterpriseops_api.simulation.seed import seed
from enterpriseops_api.inference.summary_provider import parse_response, SummaryProvider
from enterpriseops_demo.__main__ import provision, run_pending_rollbacks, temporary_database
from enterpriseops_demo.runbooks import demo_policy
from enterpriseops_demo.incident_graph import observer_session, session_token


class ProviderTest(unittest.TestCase):
    def test_vertex_wire_contract_without_network(self):
        target = "projects/example-ops-dev/locations/us-west1/publishers/google/models/gemini-test"
        visited = []
        def reply(request):
            visited.append(request.url.host)
            if request.url.host == "metadata.google.internal":
                self.assertEqual(request.headers["Metadata-Flavor"], "Google")
                return httpx.Response(200, json={"access_token": "fixture-token"}, headers={"Metadata-Flavor": "Google"})
            self.assertEqual(request.url.path, "/v1/" + target + ":generateContent")
            self.assertEqual(request.headers["Authorization"], "Bearer fixture-token")
            body = json.loads(request.content)
            self.assertNotIn("tools", body)
            self.assertEqual(body["generationConfig"]["maxOutputTokens"], 192)
            return httpx.Response(200, json={"candidates": [{"finishReason": "STOP", "content": {"parts": [
                {"thought": True, "text": "hidden"}, {"text": "Release evidence summary."}]}}],
                "usageMetadata": {"promptTokenCount": 10, "thoughtsTokenCount": 2, "totalTokenCount": 19}})
        client = httpx.AsyncClient(transport=httpx.MockTransport(reply))
        with patch("enterpriseops_api.inference.summary_provider.httpx.AsyncClient", return_value=client):
            body = asyncio.run(SummaryProvider("vertex", target).generate({"change": "fixture"}))
        text, usage = parse_response(body)
        self.assertEqual(visited, ["metadata.google.internal", "us-west1-aiplatform.googleapis.com"])
        self.assertEqual(text, "Release evidence summary.")
        self.assertNotIn("candidatesTokenCount", usage)
        body["candidates"][0]["finishReason"] = "SAFETY"
        self.assertEqual(parse_response(body), (None, usage))


@unittest.skipUnless(which("pg_ctl") and which("initdb") and os.geteuid() != 0, "requires local PostgreSQL")
class SummaryAccountingTest(unittest.TestCase):
    def test_concurrency_failure_and_revocation(self):
        with TemporaryDirectory(dir="/tmp") as temp, temporary_database(Path(temp)) as dsn:
            runs = provision(dsn)
            ledger = Path(temp) / "ledger.sqlite3"
            seed(ledger)
            provider = SummaryProvider("synthetic", "fixture-v1")
            policy = demo_policy()
            api = create_app(ledger, approval_dsn=dsn("demo_review"), summary_provider=provider,
                             runbook_sources=policy.sources, runbook_reader=policy.reader)
            with TestClient(api) as client:
                for n, run in enumerate(runs):
                    token = observer_session(run, dsn, supervised=True, fixture_summary=True)
                    headers = {"Authorization": "Bearer " + token}
                    path = f"/v1/approval-runs/{run.scope.run_id}/proposals/{run.action_id}"
                    fingerprint = client.get(path, headers=headers).json()["fingerprint"]
                    path += "/evidence-summary/" + fingerprint
                    wrong = session_token(run, dsn, run.scope.tenant_id)
                    self.assertEqual(client.post(path, headers={"Authorization": "Bearer " + wrong}).status_code, 404)
                    self.assertEqual(client.post(path.replace(str(run.scope.run_id), str(runs[1-n].scope.run_id)),
                                                 headers=headers).status_code, 401)
                    self.assertEqual(client.get(path, headers=headers).json()["state"], "ready")
                    started, release = Event(), Event()
                    calls = []
                    async def generate(_, facts):
                        calls.append(facts)
                        started.set()
                        if not release.wait(5):
                            raise TimeoutError
                        if n:
                            raise httpx.ReadTimeout("synthetic lost response")
                        return {"usageMetadata": {"totalTokenCount": 17}, "candidates": []}
                    with patch.object(SummaryProvider, "generate", generate), ThreadPoolExecutor(1) as pool:
                        first = pool.submit(client.post, path, headers=headers)
                        try:
                            self.assertTrue(started.wait(5))
                            duplicate = client.post(path, headers=headers).json()
                            self.assertEqual(duplicate["state"], "reserved")
                            if not n:
                                with psycopg.connect(dsn("demo_admin")) as admin:
                                    admin.execute("UPDATE enterpriseops_workflow.evidence_summary_calls SET enabled=false WHERE call_id=%s",
                                                  (duplicate["call_id"],))
                        finally:
                            release.set()
                        self.assertEqual(first.result(timeout=5).status_code, 200 if n else 404)
                        again = client.post(path, headers=headers)
                        if n:
                            self.assertEqual(again.json()["state"], "unavailable")
                            self.assertIsNone(again.json()["usage"])
                        else:
                            self.assertEqual(again.status_code, 404)
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(set(calls[0]), {"change","deployed","previous"})
                    with psycopg.connect(dsn("demo_admin")) as admin:
                        rows = admin.execute("SELECT state,usage FROM enterpriseops_workflow.evidence_summary_calls WHERE run_id=%s",
                                             (run.scope.run_id,)).fetchall()
                    self.assertEqual(rows, [("unavailable", None if n else {"totalTokenCount": 17})])
                    approval_path = f"/v1/approval-runs/{run.scope.run_id}/proposals/{run.action_id}"
                    review_headers = {"Authorization": "Bearer " + wrong}
                    self.assertIsNone(client.get(approval_path, headers=review_headers).json()["decision"])
                    decision = client.post(approval_path + "/decision", headers=review_headers,
                                           json={"version": 1, "fingerprint": fingerprint, "decision": "approved"})
                    self.assertEqual(decision.status_code, 200, decision.text)
                    with psycopg.connect(dsn("demo_worker")) as worker:
                        run_pending_rollbacks(worker, [run], ledger)
                    self.assertEqual(client.get(approval_path, headers=review_headers).json()["delivery"]["outcome"], "verified")
                    if n:
                        with closing(sqlite3.connect(ledger)) as db, db:
                            db.execute("""UPDATE deployments SET payload=json_set(payload,'$.detail.change','Revised evidence')
                                          WHERE customer_id=?""", (run.scope.tenant_id,))
                        self.assertEqual(client.get(path, headers=headers).status_code, 409)
