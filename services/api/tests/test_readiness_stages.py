"""A committed profile survives loss of its source and resumes only for its assigned investigation."""
import json
import os
from pathlib import Path
from shutil import which
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from enterpriseops_demo.__main__ import API, provision, temporary_database


@unittest.skipUnless(which("pg_ctl") and which("initdb") and os.geteuid() != 0, "requires local PostgreSQL")
class ReadinessStagesTest(unittest.TestCase):
    def test_two_tenant_resume(self):
        examples = API / "examples" / "readiness"
        with TemporaryDirectory(dir="/tmp") as temp, temporary_database(Path(temp)) as dsn:
            runs = provision(dsn)
            env = os.environ | {"ENTERPRISEOPS_READINESS_DSN": dsn("demo_readiness")}
            assessment = str(uuid4())
            for name, run in zip(("northstar", "contoso"), runs, strict=True):
                contract = examples / f"{name}.contract.json"
                key = ["--save-for", str(run.scope.run_id), str(run.action_id), assessment]
                base = [sys.executable, "-m", "enterpriseops_api.integrations.bigquery_readiness"]
                fixture = Path(temp) / "source.json"
                fixture.write_bytes((examples / f"{name}.metadata.json").read_bytes())
                def invoke(*args):
                    return subprocess.run([*base, *args], cwd=API, env=env, capture_output=True, text=True, timeout=45)

                first = invoke(contract, *key, "--profile-only", "--synthetic", fixture)
                self.assertEqual(first.returncode, 0, first.stderr)
                fixture.unlink()
                other = examples / ("contoso.contract.json" if name == "northstar" else "northstar.contract.json")
                self.assertEqual(invoke(other, *key, "--resume").returncode, 2)
                changed = json.loads(contract.read_text())
                changed["freshness"]["max_age_minutes"] += 1
                override = Path(temp) / "changed.json"
                override.write_text(json.dumps(changed))
                self.assertEqual(invoke(override, *key, "--resume").returncode, 2)
                reviewer = os.getenv("EOPS_TEST_READINESS")
                finished = invoke(contract, *key, "--resume", *(["--reviewer-python", reviewer] if reviewer else []))
                self.assertEqual(finished.returncode, 1, finished.stderr)
                report = json.loads(finished.stdout)
                self.assertEqual(report["review"]["status"], "blocked")
                checks = [item["check"] for item in report["review"]["actions"]]
                self.assertIn("key_quality", checks)
                self.assertEqual("freshness" in checks, name == "contoso")
                # Completed replay does not invoke the reviewer or read the deleted fixture.
                replay = invoke(contract, *key, "--resume", "--reviewer-python", "/missing/reviewer")
                self.assertEqual(json.loads(replay.stdout), report)
