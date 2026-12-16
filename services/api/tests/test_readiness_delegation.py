"""Exercise the supervisor, isolated reviewer and scoped publication across real processes."""
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest

import psycopg
import requests

from enterpriseops_api.readiness.readiness_review import findings
from enterpriseops_api.simulation.seed import seed
from enterpriseops_demo.__main__ import API, assign_readiness, free_port, provision, serve, temporary_database
from enterpriseops_evals.workflow_traces import collector
from enterpriseops_demo.incident_graph import session_token, supervisor_service


@unittest.skipUnless(os.getenv("EOPS_TEST_SUPERVISOR") and os.getenv("EOPS_TEST_READINESS"),
                     "requires both isolated workflow environments")
class ReadinessDelegationTest(unittest.TestCase):
    def test_authorized_review_and_recovery(self):
        pending = []
        with TemporaryDirectory(dir="/tmp") as temp, temporary_database(Path(temp)) as dsn:
            north, south = provision(dsn, pending_reviews=pending)
            run, assessment = pending[0]
            self.assertEqual(run, north)
            headers = {"Authorization": "Bearer " + assign_readiness(dsn, north, assessment)}
            other = {"Authorization": "Bearer " + session_token(south, dsn, south.scope.tenant_id)}
            port = free_port()
            api = f"http://127.0.0.1:{port}"
            ledger = Path(temp) / "evidence.sqlite3"
            seed(ledger)
            env = os.environ | {"ENTERPRISEOPS_EVIDENCE_DB": str(ledger), "ENTERPRISEOPS_APPROVALS_DSN": dsn("demo_review")}
            path = f"/runs/{north.scope.run_id}/actions/{north.action_id}/readiness/{assessment}"
            work = f"{api}/v1/approval-runs/{north.scope.run_id}/proposals/{north.action_id}/readiness/{assessment}/review"
            with serve([sys.executable, "-m", "uvicorn", "enterpriseops_demo.runbooks:create_app", "--factory",
                        "--port", str(port), "--no-access-log"], API, env, api + "/health", Event()):
                profile = requests.get(work, headers=headers, timeout=5).json()
                body = {"evidence_hash": profile["evidence_hash"], "review": findings(profile["profile"])}
                for invalid in (body | {"evidence_hash": "0"*64}, body | {"review": {"status": "ready", "actions": []}}):
                    self.assertEqual(requests.post(work, headers=headers, json=invalid, timeout=5).status_code, 409)
                self.assertIsNone(requests.get(work, headers=headers, timeout=5).json()["report"])
                with psycopg.connect(dsn("demo_admin")) as admin:
                    admin.execute("DELETE FROM enterpriseops_workflow.readiness_reviewers WHERE assessment_id=%s", (assessment,))
                self.assertEqual(requests.post(work, headers=headers, json=body, timeout=5).status_code, 404)
                headers = {"Authorization": "Bearer " + assign_readiness(dsn, north, assessment)}
                self.assertIsNone(requests.get(work, headers=headers, timeout=5).json()["report"])
                supervisor_python = os.environ["EOPS_TEST_SUPERVISOR"]
                trace_endpoint, records = self.enterContext(collector()) if os.getenv("EOPS_TEST_TRACE") else (None, [])
                with supervisor_service(supervisor_python, api, reviewer_python=os.environ["EOPS_TEST_READINESS"],
                                        trace_endpoint=trace_endpoint) as sup:
                    self.assertEqual(requests.post(sup + path, headers=other, timeout=10).status_code, 401)
                    denied = requests.post(sup + path.replace(str(assessment), str(pending[1][1])), headers=headers, timeout=10)
                    self.assertEqual(denied.status_code, 404)
                    completed = requests.post(sup + path, headers=headers, timeout=50)
                    self.assertEqual(completed.status_code, 200, completed.text)
                    self.assertEqual(completed.json()["review"], body["review"])
                with supervisor_service(supervisor_python, api, reviewer_python="/missing/reviewer",
                                        trace_endpoint=trace_endpoint) as restarted:
                    replay = requests.post(restarted + path, headers=headers, timeout=10)
                    self.assertEqual(replay.json(), completed.json())
                    with psycopg.connect(dsn("demo_admin")) as admin:
                        admin.execute("DELETE FROM enterpriseops_workflow.readiness_reviewers WHERE assessment_id=%s", (assessment,))
                    self.assertEqual(requests.post(work, headers=headers, json=body, timeout=5).status_code, 404)
                    denied = requests.post(restarted + path, headers=headers, timeout=10)
                    self.assertEqual(denied.status_code, 404)
                    self.assertEqual(denied.headers["Cache-Control"], "no-store")
                    self.assertNotIn("etag", denied.text)

                if trace_endpoint:
                    roots = [s for s in records if s["name"] == "supervisor.readiness"]
                    self.assertEqual(len(roots), 5)
                    self.assertEqual(sum(s["status"] == 2 and not s["attributes"] for s in roots), 3)
                    child, = [s for s in records if s["name"] == "readiness.review"]
                    parent, = [s for s in roots if s["span_id"] == child["parent"]]
                    self.assertEqual(parent["trace_id"], child["trace_id"])
                    self.assertEqual(parent["attributes"]["workflow.operation_id"], str(assessment))
