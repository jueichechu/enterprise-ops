"""Exercise the same scoped receipts as the specialist, without sending provider requests."""
import json
import os
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import psycopg

from enterpriseops_api.main import create_app
from enterpriseops_api.simulation.seed import seed
from enterpriseops_api.inference.summary_provider import SummaryProvider
from enterpriseops_demo.__main__ import provision, temporary_database
from enterpriseops_demo.incident_graph import observer_session
from enterpriseops_demo.runbooks import demo_policy


@unittest.skipUnless(which("pg_ctl") and which("initdb") and os.geteuid() != 0, "requires local PostgreSQL")
class IncidentDecisions(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(TemporaryDirectory(dir="/tmp")))
        dsn = self.enterContext(temporary_database(tmp))
        north, _ = provision(dsn)
        ledger = tmp / "ledger"
        seed(ledger)
        token = observer_session(north, dsn, supervised=True, fixture_tool=True, decision_limit=5)
        self.admin = self.enterContext(psycopg.connect(dsn("demo_admin"), autocommit=True))
        self.admin.execute("UPDATE enterpriseops_workflow.evidence_summary_calls SET provider='vertex', target='test'")
        policy = demo_policy()
        self.client = self.enterContext(TestClient(create_app(
            ledger, approval_dsn=dsn("demo_review"), runbook_sources=policy.sources,
            runbook_reader=policy.reader, summary_provider=SummaryProvider("vertex", "test"))))
        self.client.headers.update({"Authorization": "Bearer " + token, "MCP-Protocol-Version": "2025-11-25"})
        self.path = f"/v1/approval-runs/{north.scope.run_id}/proposals/{north.action_id}"
        self.fingerprint = self.client.get(self.path).json()["fingerprint"]
        self.payloads = []
        self.action = "read_release"

        async def reply(_, payload):
            self.payloads.append(payload)
            return {"candidates": [{"finishReason": "STOP", "content": {"parts": [
                {"functionCall": {"name": self.action, "args": {}}}]}}], "usageMetadata": {"totalTokenCount": 77}}

        self.enterContext(patch.object(SummaryProvider, "request", reply))

    def choose(self, step):
        return self.client.post(f"{self.path}/tool-choice/{self.fingerprint}?step={step}")

    def read(self, step):
        return self.client.post(f"{self.path}/mcp/{self.fingerprint}?step={step}", json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": self.action}})

    def test_order_feedback_terminal_and_replay(self):
        self.assertEqual(self.choose(6).status_code, 422)
        self.assertEqual(self.choose(2).status_code, 409)
        first = self.choose(1).json()
        self.assertEqual(self.choose(2).status_code, 409)
        observed = self.read(1).json()
        self.assertEqual(self.read(1).json(), observed)
        self.action = "read_runbook"
        second = self.choose(2).json()
        payload = self.payloads[-1]
        context = json.loads(payload["contents"][0]["parts"][0]["text"])
        self.assertEqual(context["observations"], [{"tool": "read_release", "verified": True}])
        allowed = payload["toolConfig"]["functionCallingConfig"]["allowedFunctionNames"]
        self.assertEqual(set(allowed), {"read_runbook", "read_history", "escalate"})
        self.assertEqual(self.read(2).status_code, 200)
        self.action = "request_review"
        self.assertEqual(self.choose(3).json()["selected_tool"], "request_review")
        self.assertEqual(self.read(3).status_code, 404)
        self.assertEqual(self.choose(4).status_code, 409)
        self.assertEqual(self.choose(1).json(), first)
        self.assertEqual(self.choose(2).json(), second)
        self.assertEqual(len(self.payloads), 3)
        self.assertIsNone(self.client.get(self.path).json()["decision"])
        self.admin.execute("UPDATE enterpriseops_workflow.evidence_summary_calls SET enabled=false WHERE decision_step=1")
        self.assertEqual(self.choose(2).status_code, 409)
        self.assertEqual(self.read(2).status_code, 409)

    def test_repeated_model_action_is_charged_once_then_stops(self):
        self.choose(1)
        self.read(1)
        blocked = self.choose(2).json()
        self.assertEqual(blocked["state"], "unavailable")
        self.assertIsNone(blocked["selected_tool"])
        self.assertEqual(blocked["usage"]["totalTokenCount"], 77)
        self.assertEqual(self.choose(2).json(), blocked)
        self.assertEqual(self.choose(3).status_code, 409)
        self.assertEqual(len(self.payloads), 2)

    def test_time_and_token_limits_prevent_dispatch(self):
        self.choose(1)
        self.read(1)
        self.admin.execute("""UPDATE enterpriseops_workflow.evidence_summary_calls
            SET started_at=now()-interval '1 minute' WHERE decision_step=1""")
        self.assertEqual(self.choose(2).status_code, 409)
        self.admin.execute("""UPDATE enterpriseops_workflow.evidence_summary_calls
            SET started_at=now(), usage='{"totalTokenCount":8100}' WHERE decision_step=1""")
        self.assertEqual(self.choose(2).status_code, 409)
        self.assertEqual(len(self.payloads), 1)

    def test_last_decision_only_permits_escalation_without_both_checks(self):
        self.admin.execute("""DELETE FROM enterpriseops_workflow.evidence_summary_calls WHERE decision_step>2""")
        self.admin.execute("""UPDATE enterpriseops_workflow.evidence_summary_calls SET decision_limit=2""")
        self.choose(1)
        self.read(1)
        self.action = "escalate"
        result = self.choose(2).json()
        self.assertEqual(result["selected_tool"], "escalate")
        choices = self.payloads[-1]["toolConfig"]["functionCallingConfig"]["allowedFunctionNames"]
        self.assertEqual(choices, ["escalate"])
        self.assertEqual(self.read(2).status_code, 404)
        self.assertEqual(self.choose(3).status_code, 404)
        self.assertIsNone(self.client.get(self.path).json()["decision"])

    def test_history_feedback_is_scoped_and_invalidated(self):
        self.action = "read_history"
        self.choose(1)
        observation = json.loads(self.read(1).json()["result"]["content"][0]["text"])
        self.assertTrue(observation["citations"])
        self.action = "read_runbook"
        self.choose(2)
        data = json.loads(self.payloads[-1]["contents"][0]["parts"][0]["text"])
        self.assertEqual(data["observations"], [{"tool": "read_history", "verified": True,
                                                "matches": len(observation["citations"])}])
        self.admin.execute("DELETE FROM enterpriseops_workflow.investigation_sources")
        self.action = "read_history"
        self.assertEqual(self.read(1).status_code, 409)
        self.assertEqual(self.choose(2).status_code, 409)
        self.assertEqual(len(self.payloads), 2)
