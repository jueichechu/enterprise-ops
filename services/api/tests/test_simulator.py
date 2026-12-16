from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
import unittest
from uuid import uuid4

from psycopg.errors import InsufficientPrivilege, LockNotAvailable

from enterpriseops_api.simulation.simulator import (
    RollbackProposal, RollbackRejected, decide_rollback, execute_rollback,
    publish_rollback, revoke_rollback, verify_rollback,
)
from enterpriseops_api.workflows.workflow_intake import RunScope, scoped_transaction
from test_workflow_intake import ADMIN, POSTGRES_AVAILABLE, SIMULATOR, WORKER, temporary_postgres


@unittest.skipUnless(POSTGRES_AVAILABLE, "Requires local PostgreSQL tools and a non-root Unix account")
class SimulatorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.database = cls.enterClassContext(temporary_postgres(simulator=True))

    def setUp(self):
        self.scope = RunScope("northstar-commerce", "demo", uuid4())
        self.proposer, self.approver, self.executor, self.verifier = (uuid4() for _ in range(4))
        self.proposal = RollbackProposal(
            action_id=uuid4(), version=1, operation_id=uuid4(), service_id="checkout-api",
            expected_revision=1, expected_release="v2.8.1", rollback_release="v2.8.0",
            evidence_refs=("synthetic-deployment-INC-1042",),
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        with self.database.connect(ADMIN) as connection:
            connection.execute(
                """INSERT INTO enterpriseops_workflow.simulator_deployments
                           (tenant_id, environment, run_id, service_id, release, rollback_release,
                            revision, healthy, rollback_healthy)
                   VALUES (%s, %s, %s, 'checkout-api', 'v2.8.1', 'v2.8.0', 1, false, true)""",
                self.scope.key,
            )
            with connection.cursor() as cursor:
                cursor.executemany(
                    """INSERT INTO enterpriseops_workflow.simulator_permissions
                               (tenant_id, environment, run_id, principal_id, permission)
                       VALUES (%s, %s, %s, %s, %s)""",
                    [(*self.scope.key, principal, permission) for principal, permission in (
                        (self.proposer, "propose"), (self.approver, "approve"),
                        (self.executor, "execute"), (self.verifier, "verify"),
                    )],
                )

    def prepare(self, connection, proposal=None, decision="approved"):
        proposal = proposal or self.proposal
        publish_rollback(connection, self.scope, self.proposer, proposal)
        decide_rollback(connection, self.scope, self.approver, proposal, decision)

    def target_and_receipts(self):
        with self.database.connect(ADMIN) as connection:
            return connection.execute(
                """SELECT release, revision, healthy,
                          (SELECT count(*) FROM enterpriseops_workflow.rollback_receipts
                            WHERE (tenant_id, environment, run_id) = (%s, %s, %s))
                     FROM enterpriseops_workflow.simulator_deployments
                    WHERE (tenant_id, environment, run_id) = (%s, %s, %s)""",
                (*self.scope.key, *self.scope.key),
            ).fetchone()

    def test_exact_approval_executes_and_separate_verification_survives_restart(self):
        with self.database.connect(SIMULATOR) as connection:
            self.prepare(connection)
            self.assertIsNone(verify_rollback(connection, self.scope, self.verifier, self.proposal))
            original = execute_rollback(connection, self.scope, self.executor, self.proposal)
        self.database.stop()
        self.database.start()
        with self.database.connect(SIMULATOR) as connection:
            self.assertEqual(execute_rollback(connection, self.scope, self.executor, self.proposal), original)
            changed = self.proposal.model_copy(update={"evidence_refs": ("different-evidence",)})
            with self.assertRaisesRegex(RollbackRejected, "operation ID belongs to a different rollback"):
                execute_rollback(connection, self.scope, self.executor, changed)
            observed = verify_rollback(connection, self.scope, self.verifier, self.proposal)
        self.assertTrue(observed.verified)
        self.assertEqual((observed.observed_release, observed.observed_revision), ("v2.8.0", 2))
        self.assertEqual(self.target_and_receipts(), ("v2.8.0", 2, True, 1))

    def test_missing_rejected_or_revoked_approval_cannot_execute(self):
        with self.database.connect(SIMULATOR) as connection:
            publish_rollback(connection, self.scope, self.proposer, self.proposal)
            with self.assertRaisesRegex(RollbackRejected, "active approval"):
                execute_rollback(connection, self.scope, self.executor, self.proposal)
            decide_rollback(connection, self.scope, self.approver, self.proposal, "rejected")
            with self.assertRaisesRegex(RollbackRejected, "active approval"):
                execute_rollback(connection, self.scope, self.executor, self.proposal)
            with self.assertRaises(RollbackRejected):
                decide_rollback(connection, self.scope, self.approver, self.proposal, "approved")

            second = self.proposal.model_copy(update={"version": 2})
            self.prepare(connection, second)
            revoke_rollback(connection, self.scope, self.approver, second)
            with self.assertRaisesRegex(RollbackRejected, "active approval"):
                execute_rollback(connection, self.scope, self.executor, second)
        self.assertEqual(self.target_and_receipts(), ("v2.8.1", 1, False, 0))

    def test_approval_covers_version_parameters_evidence_and_execution_identity(self):
        with self.database.connect(SIMULATOR) as connection:
            self.prepare(connection)
            for changes in (
                {"rollback_release": "v2.7.0"}, {"expected_revision": 2}, {"service_id": "another-service"},
                {"operation_id": uuid4()}, {"evidence_refs": ("changed-evidence",)}, {"version": 2},
                {"expires_at": self.proposal.expires_at + timedelta(seconds=10)},
            ):
                with self.subTest(changes=changes), self.assertRaisesRegex(RollbackRejected, "current rollback"):
                    execute_rollback(connection, self.scope, self.executor, self.proposal.model_copy(update=changes))
            newer = self.proposal.model_copy(update={"version": 2})
            publish_rollback(connection, self.scope, self.proposer, newer)
            with self.assertRaisesRegex(RollbackRejected, "current rollback"):
                execute_rollback(connection, self.scope, self.executor, self.proposal)
            with self.assertRaisesRegex(RollbackRejected, "active approval"):
                execute_rollback(connection, self.scope, self.executor, newer)
        self.assertEqual(self.target_and_receipts(), ("v2.8.1", 1, False, 0))

    def test_expired_approval_cannot_execute(self):
        short = self.proposal.model_copy(update={"expires_at": datetime.now(timezone.utc) + timedelta(seconds=1)})
        with self.database.connect(SIMULATOR) as connection:
            self.prepare(connection, short)
            connection.execute(
                "SELECT pg_sleep(greatest(extract(epoch FROM %s - clock_timestamp()), 0))",
                (short.expires_at,),
            )
            with self.assertRaisesRegex(RollbackRejected, "expired"):
                execute_rollback(connection, self.scope, self.executor, short)
        self.assertEqual(self.target_and_receipts(), ("v2.8.1", 1, False, 0))

    def test_current_permissions_and_scope_are_enforced(self):
        with self.database.connect(SIMULATOR) as connection, self.database.connect(ADMIN) as administrator:
            publish_rollback(connection, self.scope, self.proposer, self.proposal)
            with self.assertRaisesRegex(RollbackRejected, "approve permission"):
                decide_rollback(connection, self.scope, self.proposer, self.proposal, "approved")
            decide_rollback(connection, self.scope, self.approver, self.proposal, "approved")
            with self.assertRaisesRegex(RollbackRejected, "execute permission"):
                execute_rollback(connection, self.scope, self.approver, self.proposal)
            for scope in (
                RunScope("contoso-retail", self.scope.environment, self.scope.run_id),
                RunScope(self.scope.tenant_id, "development", self.scope.run_id),
                RunScope(self.scope.tenant_id, self.scope.environment, uuid4()),
            ):
                with self.subTest(scope=scope), self.assertRaisesRegex(RollbackRejected, "execute permission"):
                    execute_rollback(connection, scope, self.executor, self.proposal)
            administrator.execute(
                """DELETE FROM enterpriseops_workflow.simulator_permissions
                    WHERE (tenant_id, environment, run_id, principal_id, permission) = (%s, %s, %s, %s, 'approve')""",
                (*self.scope.key, self.approver),
            )
            with self.assertRaisesRegex(RollbackRejected, "approve permission"):
                execute_rollback(connection, self.scope, self.executor, self.proposal)
        self.assertEqual(self.target_and_receipts(), ("v2.8.1", 1, False, 0))

    def test_permission_lock_serializes_revocation_without_runtime_grant_writes(self):
        with self.database.connect(SIMULATOR) as runtime, self.database.connect(ADMIN) as admin:
            with scoped_transaction(runtime, self.scope):
                allowed, = runtime.execute(
                    "SELECT enterpriseops_workflow.lock_simulator_permission(%s, 'approve')", (self.approver,),
                ).fetchone()
                self.assertTrue(allowed)
                with self.assertRaises(LockNotAvailable), admin.transaction():
                    admin.execute("SET LOCAL lock_timeout = '100ms'")
                    admin.execute(
                        "DELETE FROM enterpriseops_workflow.simulator_permissions WHERE principal_id = %s",
                        (self.approver,),
                    )
            with self.assertRaises(InsufficientPrivilege):
                runtime.execute("DELETE FROM enterpriseops_workflow.simulator_permissions")
        with self.database.connect(WORKER) as worker, scoped_transaction(worker, self.scope):
            with self.assertRaises(InsufficientPrivilege):
                worker.execute("SELECT enterpriseops_workflow.lock_simulator_permission(%s, 'execute')", (self.executor,))

    def test_stale_target_precondition_keeps_current_release(self):
        with self.database.connect(SIMULATOR) as connection, self.database.connect(ADMIN) as admin:
            self.prepare(connection)
            admin.execute(
                """UPDATE enterpriseops_workflow.simulator_deployments
                      SET revision = revision + 1
                    WHERE (tenant_id, environment, run_id) = (%s, %s, %s)""",
                self.scope.key,
            )
            with self.assertRaisesRegex(RollbackRejected, "preconditions changed"):
                execute_rollback(connection, self.scope, self.executor, self.proposal)
        self.assertEqual(self.target_and_receipts(), ("v2.8.1", 2, False, 0))

    def test_duplicate_concurrent_executions_share_one_receipt(self):
        with self.database.connect(SIMULATOR) as connection:
            self.prepare(connection)
        ready = Barrier(8, timeout=4)

        def run():
            with self.database.connect(SIMULATOR) as connection:
                ready.wait()
                return execute_rollback(connection, self.scope, self.executor, self.proposal)

        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(run) for _ in range(8)]
            receipts = [future.result(timeout=10) for future in futures]
        self.assertEqual(len(set(receipts)), 1)
        self.assertEqual(self.target_and_receipts(), ("v2.8.0", 2, True, 1))

    def test_distinct_approvals_for_the_same_revision_cannot_both_apply(self):
        other = self.proposal.model_copy(update={"action_id": uuid4(), "operation_id": uuid4()})
        with self.database.connect(SIMULATOR) as connection:
            self.prepare(connection)
            self.prepare(connection, other)
        ready = Barrier(2, timeout=4)

        def run(proposal):
            with self.database.connect(SIMULATOR) as connection:
                ready.wait()
                try:
                    return execute_rollback(connection, self.scope, self.executor, proposal)
                except RollbackRejected as error:
                    self.assertIn("preconditions changed", str(error))
                    return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(run, proposal) for proposal in (self.proposal, other)]
            receipts = [future.result(timeout=10) for future in futures]
        self.assertEqual(sum(receipt is not None for receipt in receipts), 1)
        self.assertEqual(self.target_and_receipts(), ("v2.8.0", 2, True, 1))

    def test_failed_receipt_insert_rolls_back_the_effect(self):
        with self.database.connect(SIMULATOR) as connection, self.database.connect(ADMIN) as admin:
            self.prepare(connection)
            admin.execute("REVOKE INSERT ON enterpriseops_workflow.rollback_receipts FROM eops_simulator")
            try:
                with self.assertRaises(InsufficientPrivilege):
                    execute_rollback(connection, self.scope, self.executor, self.proposal)
                self.assertEqual(self.target_and_receipts(), ("v2.8.1", 1, False, 0))
            finally:
                admin.execute("GRANT INSERT ON enterpriseops_workflow.rollback_receipts TO eops_simulator")
            execute_rollback(connection, self.scope, self.executor, self.proposal)
        self.assertEqual(self.target_and_receipts(), ("v2.8.0", 2, True, 1))

    def test_verification_checks_simulated_health_after_release_changes(self):
        with self.database.connect(SIMULATOR) as connection, self.database.connect(ADMIN) as admin:
            self.prepare(connection)
            admin.execute(
                """UPDATE enterpriseops_workflow.simulator_deployments SET rollback_healthy = false
                    WHERE (tenant_id, environment, run_id) = (%s, %s, %s)""",
                self.scope.key,
            )
            receipt = execute_rollback(connection, self.scope, self.executor, self.proposal)
            observed = verify_rollback(connection, self.scope, self.verifier, self.proposal)
        self.assertEqual((observed.observed_release, observed.observed_revision), (receipt.release, receipt.revision))
        self.assertFalse(observed.healthy)
        self.assertFalse(observed.verified)
