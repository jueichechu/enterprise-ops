from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
import os
from pathlib import Path
from queue import Queue
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
from time import monotonic, sleep
import unittest
from uuid import uuid4

from psycopg.conninfo import make_conninfo
from psycopg.errors import InsufficientPrivilege

from enterpriseops_api.simulation.seed import seed
from enterpriseops_api.workflows.workflow_intake import (
    LeaseLost, RunScope, accept_task, claim_task, complete_task, get_task_result,
)
from enterpriseops_api.workflows.workflow_worker import process_delivery
from test_workflow_intake import ADMIN, POSTGRES_AVAILABLE, WORKER, temporary_postgres


DEPLOYMENT_READ = {"schema_version": 1, "kind": "read_deployment_evidence", "incident_id": "INC-1042"}


@unittest.skipUnless(POSTGRES_AVAILABLE, "Requires local PostgreSQL tools and a non-root Unix account")
class WorkflowDeliveryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.database = cls.enterClassContext(temporary_postgres())

    def setUp(self):
        self.scope = RunScope("northstar-commerce", "demo", uuid4())

    def submit(self, request=None):
        with self.database.connect() as connection:
            return accept_task(
                connection, self.scope, uuid4(), DEPLOYMENT_READ if request is None else request,
            ).task_id

    def expire(self, task_id):
        with self.database.connect(ADMIN) as connection:
            connection.execute(
                """UPDATE enterpriseops_workflow.dispatch_outbox
                      SET lease_expires_at = statement_timestamp() - interval '1 second'
                    WHERE task_id = %s""",
                (task_id,),
            )

    def test_only_one_worker_claims_a_delivery(self):
        task_id = self.submit()
        ready = Barrier(8, timeout=5)

        def claim():
            with self.database.connect(WORKER) as connection:
                ready.wait()
                return claim_task(connection, self.scope, task_id)

        with ThreadPoolExecutor(max_workers=8) as workers:
            futures = [workers.submit(claim) for _ in range(8)]
            leases = [future.result(timeout=10) for future in futures]
        claims = [lease for lease in leases if lease is not None]
        self.assertEqual(len(claims), 1)
        self.assertEqual(claims[0].version, 1)
        self.assertEqual(claims[0].request, DEPLOYMENT_READ)

    def test_replacement_worker_recovers_after_restart_and_fences_old_lease(self):
        task_id = self.submit()
        with self.database.connect(WORKER) as connection:
            old = claim_task(connection, self.scope, task_id)
        self.expire(task_id)
        self.database.stop()
        self.database.start()
        with self.database.connect(WORKER) as connection:
            with self.assertRaises(LeaseLost):
                complete_task(connection, self.scope, old, {"outcome": "expired"})
            replacement = claim_task(connection, self.scope, task_id)
            self.assertEqual(replacement.version, old.version + 1)
            with self.assertRaises(LeaseLost):
                complete_task(connection, self.scope, old, {"outcome": "stale"})
            completed = complete_task(connection, self.scope, replacement, {"outcome": "verified"})
            self.assertEqual(get_task_result(connection, self.scope, task_id), completed)
            self.assertIsNone(claim_task(connection, self.scope, task_id))

    def test_completion_replay_returns_the_committed_result_and_rejects_changes(self):
        task_id = self.submit()
        result = {"outcome": "found"}
        with self.database.connect(WORKER) as connection:
            lease = claim_task(connection, self.scope, task_id, lease_for=timedelta(seconds=5))
            completed = complete_task(connection, self.scope, lease, result)
        with self.database.connect(WORKER) as connection:
            self.assertEqual(complete_task(connection, self.scope, lease, result), completed)
            with self.assertRaises(LeaseLost):
                complete_task(connection, self.scope, lease, {"outcome": "different"})
            self.assertEqual(get_task_result(connection, self.scope, task_id), completed)

    def test_completion_waiting_for_a_row_lock_rechecks_expiration(self):
        task_id = self.submit()
        with self.database.connect(WORKER) as connection:
            lease = claim_task(connection, self.scope, task_id, lease_for=timedelta(seconds=2))
        worker_pid = Queue()

        def complete():
            with self.database.connect(WORKER) as connection:
                worker_pid.put(connection.info.backend_pid)
                return complete_task(connection, self.scope, lease, {"outcome": "found"})

        with ThreadPoolExecutor(max_workers=1) as workers, self.database.connect(ADMIN) as blocker:
            with blocker.transaction():
                blocker.execute(
                    """SELECT 1 FROM enterpriseops_workflow.dispatch_outbox
                        WHERE task_id = %s FOR NO KEY UPDATE""",
                    (task_id,),
                )
                pending = workers.submit(complete)
                pid = worker_pid.get(timeout=2)
                deadline = monotonic() + 2
                while not blocker.execute(
                    "SELECT %s = ANY(pg_blocking_pids(%s))", (blocker.info.backend_pid, pid),
                ).fetchone()[0]:
                    self.assertLess(monotonic(), deadline, "The worker did not block on the delivery row.")
                    sleep(0.01)
                observed, = blocker.execute("SELECT clock_timestamp()").fetchone()
                self.assertLess(observed, lease.expires_at)
                blocker.execute(
                    "SELECT pg_sleep(greatest(extract(epoch FROM %s - clock_timestamp()), 0))",
                    (lease.expires_at,),
                )
            with self.assertRaises(LeaseLost):
                pending.result(timeout=5)

    def test_worker_scope_and_role_are_enforced(self):
        task_id = self.submit()
        with self.database.connect() as intake:
            with self.assertRaises(InsufficientPrivilege):
                claim_task(intake, self.scope, task_id)
        with self.database.connect(WORKER) as connection:
            lease = claim_task(connection, self.scope, task_id)
            completed = complete_task(connection, self.scope, lease, {"outcome": "found"})
            for scope in (
                RunScope("contoso-retail", self.scope.environment, self.scope.run_id),
                RunScope(self.scope.tenant_id, "production", self.scope.run_id),
                RunScope(self.scope.tenant_id, self.scope.environment, uuid4()),
            ):
                with self.subTest(scope=scope):
                    self.assertIsNone(claim_task(connection, scope, task_id))
                    with self.assertRaises(LeaseLost):
                        complete_task(connection, scope, lease, {"outcome": "found"})
                    self.assertIsNone(get_task_result(connection, scope, task_id))
            self.assertEqual(get_task_result(connection, self.scope, task_id), completed)

    def test_worker_retries_storage_failure_and_reads_evidence_in_scope(self):
        task_id = self.submit()
        with TemporaryDirectory() as directory, self.database.connect(WORKER) as connection:
            evidence_db = Path(directory) / "evidence.sqlite3"
            with self.assertRaises(sqlite3.Error):
                process_delivery(connection, self.scope, task_id, evidence_db)
            self.assertIsNone(get_task_result(connection, self.scope, task_id))
            self.expire(task_id)
            seed(evidence_db)
            found = process_delivery(connection, self.scope, task_id, evidence_db)
            self.assertEqual(found.result["outcome"], "found")
            self.assertEqual(found.result["evidence"]["customerId"], self.scope.tenant_id)

            wrong_tenant_task = self.submit(DEPLOYMENT_READ | {"incident_id": "INC-2031"})
            result = process_delivery(connection, self.scope, wrong_tenant_task, evidence_db)
            self.assertEqual(result.result, {"outcome": "not_found"})

            for extra in ({"tenant_id": "contoso-retail"}, {"schema_version": 2}, {"schema_version": True}):
                with self.subTest(extra=extra):
                    malformed_task = self.submit(DEPLOYMENT_READ | extra)
                    result = process_delivery(connection, self.scope, malformed_task, evidence_db)
                    self.assertEqual(result.result, {"outcome": "invalid_request"})

    def test_worker_cli_replays_result_in_a_fresh_process(self):
        task_id = self.submit()
        dsn = make_conninfo(host=str(self.database.socket_dir), port=5432, dbname="postgres", user=WORKER)
        env = os.environ | {"ENTERPRISEOPS_WORKFLOW_DSN": dsn}
        with TemporaryDirectory() as directory:
            evidence_db = Path(directory) / "evidence.sqlite3"
            seed(evidence_db)
            command = [
                sys.executable, "-m", "enterpriseops_api.workflows.workflow_worker", "--tenant", self.scope.tenant_id,
                "--environment", self.scope.environment, "--run-id", str(self.scope.run_id), "--task-id",
                str(task_id), "--evidence-db", str(evidence_db),
            ]
            first = subprocess.check_output(command, env=env, text=True, timeout=10)
            evidence_db.unlink()
            recovered = subprocess.check_output(command, env=env, text=True, timeout=10)
        self.assertEqual(json.loads(first), json.loads(recovered))
        self.assertEqual(json.loads(recovered)["result"]["outcome"], "found")

    def test_delivery_migration_preserves_preexisting_queued_work(self):
        with temporary_postgres(delivery=False) as old_database:
            with old_database.connect() as intake:
                accepted = accept_task(intake, self.scope, uuid4(), DEPLOYMENT_READ)
            old_database.migrate_delivery()
            with old_database.connect(WORKER) as worker:
                lease = claim_task(worker, self.scope, accepted.task_id)
            self.assertEqual(lease.version, 1)
            self.assertEqual(lease.request, DEPLOYMENT_READ)
