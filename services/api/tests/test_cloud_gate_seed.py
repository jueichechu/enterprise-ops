import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path
import secrets
from shutil import which
from tempfile import TemporaryDirectory
import unittest

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from enterpriseops_demo.__main__ import SCENARIOS, temporary_database
from enterpriseops_demo.cloud_database import initialize


@unittest.skipUnless(which("initdb") and which("pg_ctl") and os.geteuid() != 0, "needs disposable PostgreSQL")
class HostedGateSeedTest(unittest.TestCase):
    def test_two_grants_and_repeat_setup(self):
        with TemporaryDirectory(dir="/tmp") as directory, temporary_database(Path(directory)) as dsn:
            with psycopg.connect(dsn("demo_admin"), autocommit=True) as admin:
                admin.execute("CREATE DATABASE enterpriseops")
                admin.execute("CREATE DATABASE incident_checkpoints")
            config = {"target": "projects/example-ops-dev/locations/global/publishers/google/models/gemini-test",
                      "cases": {s.tenant: {"token": secrets.token_urlsafe(32), "pin": "runbook-sha256/" + "a"*64}
                                for s in SCENARIOS}}
            config.update({key: secrets.token_urlsafe(32) for key in ("worker_password","owner_password","writer_password")})
            database = [make_conninfo(dsn(user), dbname="enterpriseops", password=secrets.token_urlsafe(32))
                        for user in ("demo_admin","demo_review","demo_identity")]
            args = (*database, conninfo_to_dict(database[0])["host"], "https://accounts.google.com", "synthetic-reviewer")
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertTrue(initialize(*args, gate=config))
                self.assertFalse(initialize(*args, gate=config))
            cases = json.loads(output.getvalue())["gate_cases"]
            self.assertEqual({r["tenant"] for r in cases}, {s.tenant for s in SCENARIOS})
            with psycopg.connect(database[0]) as admin:
                grants = admin.execute("SELECT purpose,state,target FROM enterpriseops_workflow.evidence_summary_calls").fetchall()
                self.assertEqual(grants, [("tool_choice","ready",config["target"])]*2)
                self.assertEqual(admin.execute("""SELECT pg_get_userbyid(datdba) FROM pg_database
                    WHERE datname='incident_checkpoints'""").fetchone()[0], "ck_owner")
