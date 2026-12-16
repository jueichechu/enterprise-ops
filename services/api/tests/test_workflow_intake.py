from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
from pathlib import Path
from shlex import quote
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from uuid import uuid4

import psycopg
from psycopg.errors import InsufficientPrivilege

from enterpriseops_api.workflows.workflow_intake import OperationConflict, RunScope, accept_task, get_task


MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"
RUNTIME = "eops_intake"
ADMIN = "eops_test_admin"
WORKER = "eops_worker"
DISPATCHER = "eops_dispatcher"
SIMULATOR = "eops_simulator"
APPROVAL_API = "eops_approval_api"
PROPOSAL_API = "eops_proposal_api"
ROLLBACK_WORKER = "eops_rollback_worker"
SESSION_ISSUER = "eops_session_issuer"
POSTGRES_AVAILABLE = os.name == "posix" and os.geteuid() != 0 and shutil.which("initdb") and shutil.which("pg_ctl")


class TestDatabase:
    def __init__(self, directory):
        self.directory = directory
        self.data = directory / "data"
        self.socket_dir = directory / "socket"
        self.socket_dir.mkdir(mode=0o700)

    def initialize(self):
        subprocess.run(
            ["initdb", "-D", self.data, "-U", ADMIN, "--auth=trust", "--no-locale", "--encoding=UTF8"],
            check=True, stdout=subprocess.DEVNULL, timeout=30,
        )

    def start(self):
        options = f"-h '' -k {quote(str(self.socket_dir))} -p 5432 -c unix_socket_permissions=0700"
        subprocess.run(
            ["pg_ctl", "-D", self.data, "-l", self.directory / "postgres.log", "-w", "-t", "10",
             "-o", options, "start"],
            check=True, stdout=subprocess.DEVNULL, timeout=15,
        )

    def stop(self):
        if (self.data / "postmaster.pid").exists():
            subprocess.run(
                ["pg_ctl", "-D", self.data, "-m", "fast", "-w", "-t", "10", "stop"],
                check=True, stdout=subprocess.DEVNULL, timeout=15,
            )
        if (self.socket_dir / ".s.PGSQL.5432").exists():
            raise RuntimeError("The temporary PostgreSQL socket is still open.")

    def connect(self, user=RUNTIME):
        return psycopg.connect(
            host=str(self.socket_dir), port=5432, dbname="postgres", user=user, autocommit=True,
            connect_timeout=3, options="-c statement_timeout=5000",
        )

    def migrate(self, *, delivery=True):
        with self.connect(ADMIN) as connection:
            connection.execute("CREATE ROLE eops_migration NOLOGIN")
            connection.execute("CREATE ROLE eops_intake LOGIN NOSUPERUSER NOBYPASSRLS")
            connection.execute("CREATE ROLE eops_worker LOGIN NOSUPERUSER NOBYPASSRLS")
            connection.execute("GRANT CREATE ON DATABASE postgres TO eops_migration")
            connection.execute("SET ROLE eops_migration")
            connection.execute((MIGRATIONS / "0001_workflow_intake.sql").read_text())
            connection.execute("GRANT USAGE ON SCHEMA enterpriseops_workflow TO eops_intake")
            connection.execute("GRANT SELECT, INSERT ON ALL TABLES IN SCHEMA enterpriseops_workflow TO eops_intake")
        if delivery:
            self.migrate_delivery()

    def migrate_delivery(self):
        with self.connect(ADMIN) as connection:
            connection.execute("SET ROLE eops_migration")
            connection.execute((MIGRATIONS / "0002_workflow_delivery.sql").read_text())
            connection.execute("GRANT USAGE ON SCHEMA enterpriseops_workflow TO eops_worker")
            connection.execute("GRANT SELECT ON ALL TABLES IN SCHEMA enterpriseops_workflow TO eops_worker")
            connection.execute(
                """GRANT UPDATE (lease_version, lease_expires_at, completed_at, result)
                   ON enterpriseops_workflow.dispatch_outbox TO eops_worker"""
            )

    def migrate_simulator(self):
        with self.connect(ADMIN) as connection:
            connection.execute("CREATE ROLE eops_simulator LOGIN NOSUPERUSER NOBYPASSRLS")
            connection.execute("CREATE ROLE eops_approval_api LOGIN NOSUPERUSER NOBYPASSRLS")
            connection.execute("CREATE ROLE eops_proposal_api LOGIN NOSUPERUSER NOBYPASSRLS")
            connection.execute("CREATE ROLE eops_rollback_worker LOGIN NOSUPERUSER NOBYPASSRLS")
            connection.execute("CREATE ROLE eops_session_issuer LOGIN NOSUPERUSER NOBYPASSRLS")
            connection.execute("SET ROLE eops_migration")
            connection.execute((MIGRATIONS / "0003_approved_rollback.sql").read_text())
            connection.execute((MIGRATIONS / "0004_approval_run_sessions.sql").read_text())
            connection.execute((MIGRATIONS / "0005_identity_run_memberships.sql").read_text())
            connection.execute((MIGRATIONS / "0008_investigation_sessions.sql").read_text())
            connection.execute((MIGRATIONS / "0009_replacement_target.sql").read_text())
            connection.execute((MIGRATIONS / "0010_readiness_reports.sql").read_text())
            connection.execute((MIGRATIONS / "0011_incident_delegations.sql").read_text())
            connection.execute("GRANT SELECT ON enterpriseops_workflow.incident_supervisors TO eops_approval_api")
            connection.execute("GRANT SELECT, INSERT ON enterpriseops_workflow.incident_delegations TO eops_approval_api")
            connection.execute("GRANT SELECT ON enterpriseops_workflow.readiness_reports TO eops_approval_api")
            connection.execute("""
                GRANT USAGE ON SCHEMA enterpriseops_workflow TO eops_simulator;
                GRANT EXECUTE ON FUNCTION enterpriseops_workflow.lock_simulator_permission(uuid, text)
                    TO eops_simulator;
                GRANT EXECUTE ON FUNCTION enterpriseops_workflow.lock_rollback_proposal(uuid)
                    TO eops_simulator, eops_approval_api;
                GRANT SELECT, INSERT ON enterpriseops_workflow.rollback_proposals,
                    enterpriseops_workflow.rollback_decisions, enterpriseops_workflow.rollback_receipts
                    TO eops_simulator;
                GRANT UPDATE (version, fingerprint, proposal) ON enterpriseops_workflow.rollback_proposals
                    TO eops_simulator;
                GRANT UPDATE (revoked_at) ON enterpriseops_workflow.rollback_decisions TO eops_simulator;
                GRANT SELECT, UPDATE (release, revision, healthy) ON enterpriseops_workflow.simulator_deployments
                    TO eops_simulator;
                GRANT USAGE ON SCHEMA enterpriseops_workflow TO eops_approval_api;
                GRANT EXECUTE ON FUNCTION enterpriseops_workflow.resolve_approval_session(bytea, uuid),
                    enterpriseops_workflow.lock_simulator_permission(uuid, text) TO eops_approval_api;
                GRANT SELECT ON enterpriseops_workflow.rollback_proposals, enterpriseops_workflow.rollback_decisions
                    TO eops_approval_api;
                GRANT INSERT ON enterpriseops_workflow.rollback_decisions TO eops_approval_api;
                GRANT SELECT, INSERT ON enterpriseops_workflow.accepted_tasks TO eops_approval_api;
                GRANT INSERT ON enterpriseops_workflow.dispatch_outbox TO eops_approval_api;
                GRANT SELECT (tenant_id, environment, run_id, task_id, lease_expires_at, completed_at, result)
                    ON enterpriseops_workflow.dispatch_outbox TO eops_approval_api;
                GRANT SELECT (tenant_id, environment, run_id, operation_id, action_id, version, fingerprint, release, executed_at)
                    ON enterpriseops_workflow.rollback_receipts TO eops_approval_api;
                GRANT USAGE ON SCHEMA enterpriseops_workflow TO eops_proposal_api;
                GRANT EXECUTE ON FUNCTION enterpriseops_workflow.resolve_approval_session(bytea, uuid),
                    enterpriseops_workflow.lock_simulator_permission(uuid, text), enterpriseops_workflow.lock_rollback_proposal(uuid),
                    enterpriseops_workflow.lock_replacement_target(uuid) TO eops_proposal_api;
                GRANT SELECT, INSERT ON enterpriseops_workflow.rollback_proposals TO eops_proposal_api;
                GRANT UPDATE (version, fingerprint, proposal) ON enterpriseops_workflow.rollback_proposals TO eops_proposal_api;
                GRANT SELECT ON enterpriseops_workflow.rollback_decisions, enterpriseops_workflow.accepted_tasks TO eops_proposal_api;
                GRANT SELECT (tenant_id, environment, run_id, task_id, lease_expires_at, completed_at, result)
                    ON enterpriseops_workflow.dispatch_outbox TO eops_proposal_api;
                GRANT SELECT (tenant_id, environment, run_id, operation_id) ON enterpriseops_workflow.rollback_receipts TO eops_proposal_api;
                GRANT USAGE ON SCHEMA enterpriseops_workflow TO eops_rollback_worker;
                GRANT EXECUTE ON FUNCTION enterpriseops_workflow.lock_rollback_proposal(uuid),
                    enterpriseops_workflow.lock_simulator_permission(uuid, text) TO eops_rollback_worker;
                GRANT SELECT ON enterpriseops_workflow.accepted_tasks, enterpriseops_workflow.dispatch_outbox,
                    enterpriseops_workflow.rollback_decisions, enterpriseops_workflow.rollback_receipts,
                    enterpriseops_workflow.simulator_deployments TO eops_rollback_worker;
                GRANT UPDATE (lease_version, lease_expires_at, completed_at, result)
                    ON enterpriseops_workflow.dispatch_outbox TO eops_rollback_worker;
                GRANT INSERT ON enterpriseops_workflow.rollback_receipts TO eops_rollback_worker;
                GRANT UPDATE (release, revision, healthy)
                    ON enterpriseops_workflow.simulator_deployments TO eops_rollback_worker;
                GRANT USAGE ON SCHEMA enterpriseops_workflow TO eops_session_issuer;
                GRANT EXECUTE ON FUNCTION
                    enterpriseops_workflow.issue_identity_review_session(text, text, uuid, bytea, timestamptz),
                    enterpriseops_workflow.issue_investigation_session(text, text, bytea, timestamptz),
                    enterpriseops_workflow.list_assigned_investigations(bytea, uuid, uuid),
                    enterpriseops_workflow.open_assigned_investigation(bytea, uuid, uuid, bytea),
                    enterpriseops_workflow.end_investigation_session(bytea)
                    TO eops_session_issuer;
            """)

    def dispatch_count(self, task_id):
        with self.connect(ADMIN) as connection:
            return connection.execute(
                "SELECT count(*) FROM enterpriseops_workflow.dispatch_outbox WHERE task_id = %s", (task_id,),
            ).fetchone()[0]

    def migrate_cloud_dispatch(self, *, recovery=True):
        with self.connect(ADMIN) as connection:
            connection.execute("CREATE ROLE eops_dispatcher LOGIN NOSUPERUSER NOBYPASSRLS")
            connection.execute("SET ROLE eops_migration")
            connection.execute((MIGRATIONS / "0006_cloud_task_submissions.sql").read_text())
            connection.execute(
                """GRANT USAGE ON SCHEMA enterpriseops_workflow TO eops_dispatcher;
                   GRANT SELECT (tenant_id, environment, run_id, task_id, enqueued_at, submitted_at, completed_at),
                         UPDATE (cloud_task_name, submitted_at)
                      ON enterpriseops_workflow.dispatch_outbox TO eops_dispatcher"""
            )
        if recovery:
            self.migrate_cloud_recovery()

    def migrate_cloud_recovery(self):
        with self.connect(ADMIN) as connection:
            connection.execute("SET ROLE eops_migration")
            connection.execute((MIGRATIONS / "0007_cloud_task_recovery.sql").read_text())
            connection.execute(
                """GRANT SELECT (cloud_task_name, lease_expires_at, cloud_dispatch_generation,
                                 cloud_checked_at, cloud_recovery_exhausted_at),
                         UPDATE (cloud_dispatch_generation, cloud_checked_at, cloud_recovery_exhausted_at)
                      ON enterpriseops_workflow.dispatch_outbox TO eops_dispatcher"""
            )


@contextmanager
def temporary_postgres(*, delivery=True, simulator=False):
    with TemporaryDirectory(prefix="enterpriseops-pg-", dir="/tmp") as directory:
        database = TestDatabase(Path(directory))
        database.initialize()
        try:
            database.start()
            database.migrate(delivery=delivery)
            if simulator:
                database.migrate_simulator()
            yield database
        finally:
            database.stop()


@unittest.skipUnless(
    POSTGRES_AVAILABLE,
    "Requires local PostgreSQL tools and a non-root Unix account",
)
class WorkflowIntakeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.database = cls.enterClassContext(temporary_postgres())

    def setUp(self):
        self.scope = RunScope("northstar-commerce", "demo", uuid4())
        self.operation_id = uuid4()
        self.request = {"workflow": "incident", "input": {"incident": "INC-1042", "revision": 1}}

    def test_lost_reply_recovers_same_task_after_database_restart(self):
        with self.database.connect() as connection:
            original = accept_task(connection, self.scope, self.operation_id, self.request)
        self.database.stop()
        self.database.start()
        with self.database.connect() as connection:
            retry = {"input": {"revision": 1, "incident": "INC-1042"}, "workflow": "incident"}
            recovered = accept_task(connection, self.scope, self.operation_id, retry)
            self.assertEqual(recovered, original)
            self.assertEqual(get_task(connection, self.scope, recovered.task_id), original)
        self.assertEqual(self.database.dispatch_count(original.task_id), 1)

    def test_concurrent_retries_share_one_receipt_and_dispatch_intent(self):
        ready = Barrier(8, timeout=5)

        def submit():
            with self.database.connect() as connection:
                ready.wait()
                return accept_task(connection, self.scope, self.operation_id, self.request)

        with ThreadPoolExecutor(max_workers=8) as workers:
            futures = [workers.submit(submit) for _ in range(8)]
            receipts = [future.result(timeout=10) for future in futures]
        self.assertEqual(len(set(receipts)), 1)
        self.assertEqual(self.database.dispatch_count(receipts[0].task_id), 1)

    def test_changed_request_is_rejected_without_adding_dispatch_intent(self):
        with self.database.connect() as connection:
            accepted = accept_task(connection, self.scope, self.operation_id, self.request)
            with self.assertRaises(OperationConflict):
                accept_task(connection, self.scope, self.operation_id, self.request | {"workflow": "readiness"})
            self.assertEqual(get_task(connection, self.scope, accepted.task_id), accepted)
        self.assertEqual(self.database.dispatch_count(accepted.task_id), 1)

    def test_missing_or_different_scope_cannot_read_the_receipt(self):
        with self.database.connect() as connection:
            accepted = accept_task(connection, self.scope, self.operation_id, self.request)
            for scope in (
                RunScope("contoso-retail", self.scope.environment, self.scope.run_id),
                RunScope(self.scope.tenant_id, "development", self.scope.run_id),
                RunScope(self.scope.tenant_id, self.scope.environment, uuid4()),
            ):
                with self.subTest(scope=scope):
                    self.assertIsNone(get_task(connection, scope, accepted.task_id))
                    with connection.transaction():
                        connection.execute(
                            """SELECT set_config('enterpriseops.tenant_id', %s, true),
                                      set_config('enterpriseops.environment', %s, true),
                                      set_config('enterpriseops.run_id', %s, true)""",
                            (scope.tenant_id, scope.environment, str(scope.run_id)),
                        )
                        task = connection.execute(
                            "SELECT task_id FROM enterpriseops_workflow.accepted_tasks WHERE task_id = %s",
                            (accepted.task_id,),
                        ).fetchone()
                        self.assertIsNone(task)
            counts = connection.execute(
                """SELECT (SELECT count(*) FROM enterpriseops_workflow.accepted_tasks),
                          (SELECT count(*) FROM enterpriseops_workflow.dispatch_outbox)"""
            ).fetchone()
            self.assertEqual(counts, (0, 0))
            self.assertEqual(get_task(connection, self.scope, accepted.task_id), accepted)

    def test_database_rejects_writes_without_scope(self):
        with self.database.connect() as connection:
            with self.assertRaises(InsufficientPrivilege):
                connection.execute(
                    """INSERT INTO enterpriseops_workflow.accepted_tasks
                               (tenant_id, environment, run_id, operation_id, request)
                       VALUES (%s, %s, %s, %s, '{}'::jsonb)""",
                    (*self.scope.key, self.operation_id),
                )

    def test_failed_dispatch_insert_rolls_back_acceptance(self):
        with self.database.connect(ADMIN) as administrator, self.database.connect() as connection:
            administrator.execute("REVOKE INSERT ON enterpriseops_workflow.dispatch_outbox FROM eops_intake")
            try:
                with self.assertRaises(InsufficientPrivilege):
                    accept_task(connection, self.scope, self.operation_id, self.request)
                self.assertEqual(
                    administrator.execute(
                        "SELECT count(*) FROM enterpriseops_workflow.accepted_tasks WHERE operation_id = %s",
                        (self.operation_id,),
                    ).fetchone()[0],
                    0,
                )
            finally:
                administrator.execute("GRANT INSERT ON enterpriseops_workflow.dispatch_outbox TO eops_intake")
            accepted = accept_task(connection, self.scope, self.operation_id, self.request)
            self.assertEqual(self.database.dispatch_count(accepted.task_id), 1)

    def test_acceptance_owns_its_transaction(self):
        with self.database.connect() as connection, connection.transaction():
            with self.assertRaisesRegex(ValueError, "idle connection"):
                accept_task(connection, self.scope, self.operation_id, self.request)
