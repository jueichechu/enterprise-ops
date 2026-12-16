from contextlib import closing
import os
from pathlib import Path
from shutil import which
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
import psycopg
from redis import ConnectionError

from enterpriseops_api.main import create_app
from enterpriseops_api.simulation.seed import seed
from enterpriseops_api.inference.summary_provider import SummaryProvider
from enterpriseops_demo.__main__ import SCENARIOS, provision, provision_scenario, temporary_database
from enterpriseops_evals.evaluate_summaries import assign
from enterpriseops_demo.incident_graph import session_token


@unittest.skipUnless(which("pg_ctl") and which("initdb") and os.geteuid() != 0, "requires local PostgreSQL")
class SummaryReuse(unittest.TestCase):
    def test_pointer_scope_revocation_and_outage(self):
        with TemporaryDirectory(dir="/tmp") as tmp, temporary_database(Path(tmp)) as dsn:
            provision(dsn)
            ledger = Path(tmp) / "ledger"
            seed(ledger)
            cache = Mock()
            cache.get.return_value = None
            provider = SummaryProvider("synthetic", "fixture-v1", compact=True)
            client = self.enterContext(TestClient(create_app(ledger, approval_dsn=dsn("demo_review"),
                                                              summary_provider=provider, summary_cache=cache)))
            with psycopg.connect(dsn("demo_admin")) as admin:
                north, south = [provision_scenario(admin, s) for s in SCENARIOS]

            group = uuid4()
            def grant(case, revision=group):
                run, proposer, template = case
                proposal = template.model_copy(update={"action_id": uuid4(), "operation_id": uuid4()})
                return assign(dsn, run, proposal, proposer, revision)

            path, headers = grant(north)
            original = client.post(path, headers=headers).json()
            pointer = UUID(original["call_id"]).bytes
            cache.set.assert_called_once_with(cache.get.call_args.args[0], pointer, ex=300)
            cache.get.return_value = pointer
            path, headers = grant(north)
            wrong = session_token(north[0], dsn, north[0].scope.tenant_id)
            self.assertEqual(client.post(path, headers={"Authorization": "Bearer " + wrong}).status_code, 404)
            cache.get.assert_called_once()
            cached = client.post(path, headers=headers).json()
            self.assertEqual(cached["reused_from"], original["call_id"])
            self.assertEqual(cached["summary"], original["summary"])
            self.assertIsNone(cached["usage"])
            # A poisoned pointer cannot cross a tenant boundary or an explicit access revision.
            for case, revision in ((south, group), (north, uuid4())):
                other_path, other_auth = grant(case, revision)
                other = client.post(other_path, headers=other_auth).json()
                self.assertIsNone(other["reused_from"])
                self.assertIsNotNone(other["usage"])
            with psycopg.connect(dsn("demo_admin")) as admin:
                admin.execute("UPDATE enterpriseops_workflow.evidence_summary_calls SET enabled=false WHERE call_id=%s",
                              (original["call_id"],))
            self.assertEqual(client.get(path, headers=headers).status_code, 409)
            cache.get.side_effect = cache.set.side_effect = ConnectionError("fixture outage")
            path, headers = grant(north)
            bypass = client.post(path, headers=headers).json()
            self.assertEqual(bypass["state"], "completed")
            self.assertIsNone(bypass["reused_from"])
            self.assertEqual(client.post(path, headers=headers).json(), bypass)
            with closing(sqlite3.connect(ledger)) as db, db:
                db.execute("UPDATE deployments SET payload=json_set(payload,'$.observedAt','2026-12-12T00:00:00Z')")
            self.assertEqual(client.get(path, headers=headers).status_code, 409)
