"""Exercise source mapping with simulated driver responses and durable report replay."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import os
from shutil import which
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import Mock
from uuid import uuid4

from fastapi.testclient import TestClient
import psycopg

from enterpriseops_api.main import create_app
from enterpriseops_api.readiness.readiness_stages import finish_profile, record_profile
from enterpriseops_api.integrations.sqlserver_readiness import Contract, profile
from enterpriseops_demo.__main__ import API, provision, temporary_database
from enterpriseops_demo.incident_graph import session_token


def mapping(name):
    return Contract.model_validate_json((API / "examples/readiness" / f"{name}.sqlserver.json").read_bytes())


class SqlServerReadiness(TestCase):
    def test_invalid_identifier_or_schema_never_reaches_aggregate(self):
        with self.assertRaises(ValueError):
            Contract.model_validate(mapping("northstar").model_dump() | {"key_column":"id] extra"})
        cursor = Mock()
        cursor.fetchall.return_value = [("customer_id", "int", False)]
        result = profile(cursor, mapping("northstar"), checked_at=datetime.now(timezone.utc))
        self.assertEqual(cursor.execute.call_count, 1)
        self.assertEqual(result["key_quality"]["status"], "incompatible")
        self.assertFalse(result["schema_ready"])

    @skipUnless(which("initdb") and which("pg_ctl") and os.geteuid() != 0, "requires disposable PostgreSQL")
    def test_two_scopes_and_saved_findings(self):
        now = datetime.now(timezone.utc)
        with TemporaryDirectory(dir="/tmp") as temp, temporary_database(Path(temp)) as dsn:
            runs = provision(dsn)
            assessment = uuid4()
            client = self.enterContext(TestClient(create_app(Path(temp)/"ledger", approval_dsn=dsn("demo_review"))))
            for name, run in zip(("northstar","contoso"), runs, strict=True):
                contract = mapping(name)
                cursor = Mock()
                bad = name == "contoso"
                cursor.fetchall.return_value = [(col, "datetime2" if i == 3 else "nvarchar", i == 2 and bad)
                                                for i, col in enumerate(contract.columns)]
                latest = now.replace(tzinfo=None) - timedelta(minutes=75 if bad else 5)
                cursor.fetchone.return_value = (latest, 3, 1, 1) if bad else (latest, 2, 0, 0)
                report = profile(cursor, contract, checked_at=now)
                sql, params = cursor.execute.call_args_list[1].args
                self.assertEqual(params[0:4:2], (run.scope.tenant_id, run.scope.environment))
                self.assertNotIn(contract.tenant, sql)
                self.assertIn("COUNT_BIG(DISTINCT record_key)", sql)
                self.assertIn(f"[{contract.table.owner}].[{contract.table.name}]", sql)
                self.assertEqual(report["freshness"]["status"], "stale" if bad else "current")
                self.assertEqual(report["key_quality"]["status"], "defects" if bad else "passed")
                key = (run.scope.run_id, run.action_id, assessment)
                with psycopg.connect(dsn("demo_readiness")) as writer:
                    record_profile(writer, contract, *key, report)
                    saved = finish_profile(writer, contract, *key, os.getenv("EOPS_TEST_READINESS"))
                    self.assertEqual(saved["review"]["status"], "blocked" if bad else "ready")
                    self.assertEqual(finish_profile(writer, contract, *key, "/missing"), saved)
                    with self.assertRaises(ValueError):
                        finish_profile(writer, mapping("northstar" if bad else "contoso"), *key)
                token = session_token(run, dsn, contract.tenant)
                path = f"/v1/approval-runs/{run.scope.run_id}/proposals/{run.action_id}/readiness"
                self.assertEqual(client.get(path, headers={"Authorization":"Bearer "+token}).json()[0], saved)
