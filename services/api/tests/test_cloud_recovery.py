from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import uuid4

from enterpriseops_api.workflows.cloud_dispatch import (
    MAX_REPLACEMENTS, MAX_SCHEDULED_SCOPES, CloudTasksConfig, CloudTasksQueue, QueueUnavailable,
    dispatch_pending, main, reconcile_pending, scheduled_scopes,
)
from enterpriseops_api.simulation.seed import seed
from enterpriseops_api.workflows.workflow_intake import RunScope, accept_task, claim_task, get_task_result
from enterpriseops_api.workflows.workflow_worker import process_delivery
from test_cloud_delivery import FixtureQueue, INVOKER, QUEUE, WORKER_URL, queue_response
from test_workflow_delivery import DEPLOYMENT_READ
from test_workflow_intake import ADMIN, DISPATCHER, POSTGRES_AVAILABLE, WORKER, temporary_postgres


class ScheduledScopesTest(unittest.TestCase):
    def test_config_rejects_missing_malformed_duplicate_and_excess_scopes(self):
        scope = {"tenant_id": "northstar-commerce", "environment": "demo", "run_id": str(uuid4())}
        overflow = [scope | {"run_id": str(uuid4())} for _ in range(MAX_SCHEDULED_SCOPES + 1)]
        for value in (None, {}, [], [scope, scope], [scope | {"unexpected": True}],
                      [scope | {"run_id": "invalid"}], [scope | {"tenant_id": " "}], overflow):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "ENTERPRISEOPS_RECONCILIATION_SCOPES"):
                scheduled_scopes(json.dumps(value))
        with self.assertRaisesRegex(ValueError, "ENTERPRISEOPS_RECONCILIATION_SCOPES"):
            scheduled_scopes("[")

    def test_scheduled_cli_cannot_override_the_deployment_scope(self):
        with (
            patch.object(sys, "argv", ["cloud_dispatch", "--scheduled", "--tenant", "other"]),
            patch("enterpriseops_api.workflows.cloud_dispatch.google.auth.default") as credentials,
            redirect_stderr(StringIO()) as error,
            self.assertRaises(SystemExit) as stopped,
        ):
            main()
        self.assertEqual(stopped.exception.code, 2)
        self.assertIn("Use --scheduled without", error.getvalue())
        credentials.assert_not_called()


@unittest.skipUnless(POSTGRES_AVAILABLE, "Requires local PostgreSQL tools and a non-root Unix account")
class CloudRecoveryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.database = cls.enterClassContext(temporary_postgres())
        cls.database.migrate_cloud_dispatch(recovery=False)
        cls.old_scope = RunScope("northstar-commerce", "demo", uuid4())
        with cls.database.connect() as connection:
            cls.old_task = accept_task(connection, cls.old_scope, uuid4(), DEPLOYMENT_READ).task_id
        old_key = json.dumps(
            (cls.old_scope.tenant_id, cls.old_scope.environment, str(cls.old_scope.run_id), str(cls.old_task)),
            separators=(",", ":"),
        ).encode()
        cls.old_name = f"{QUEUE}/tasks/{sha256(old_key).hexdigest()}"
        with cls.database.connect(ADMIN) as connection:
            connection.execute(
                """UPDATE enterpriseops_workflow.dispatch_outbox
                      SET cloud_task_name = %s, submitted_at = statement_timestamp() - interval '3 minutes'
                    WHERE task_id = %s""",
                (cls.old_name, cls.old_task),
            )
        cls.database.migrate_cloud_recovery()
        cls.evidence = Path(cls.enterClassContext(TemporaryDirectory())) / "evidence.sqlite3"
        seed(cls.evidence)

    def setUp(self):
        self.scope = RunScope("northstar-commerce", "demo", uuid4())
        self.remote = FixtureQueue()
        self.queue = CloudTasksQueue(CloudTasksConfig(QUEUE, WORKER_URL, INVOKER), self.remote.session)

    def accept(self, scope=None):
        with self.database.connect() as connection:
            return accept_task(connection, scope or self.scope, uuid4(), DEPLOYMENT_READ).task_id

    def dispatch(self, scope=None):
        with self.database.connect(DISPATCHER) as connection:
            return dispatch_pending(connection, scope or self.scope, self.queue)

    def reconcile(self, scope=None, *, limit=10):
        with self.database.connect(DISPATCHER) as connection:
            return reconcile_pending(connection, scope or self.scope, self.queue, limit=limit)

    def submission(self, task_id):
        with self.database.connect(ADMIN) as connection:
            return connection.execute(
                """SELECT cloud_task_name, cloud_dispatch_generation, cloud_checked_at, cloud_recovery_exhausted_at
                     FROM enterpriseops_workflow.dispatch_outbox WHERE task_id = %s""",
                (task_id,),
            ).fetchone()

    def age(self, *task_ids):
        with self.database.connect(ADMIN) as connection:
            connection.execute(
                """UPDATE enterpriseops_workflow.dispatch_outbox
                      SET submitted_at = statement_timestamp() - interval '3 minutes', cloud_checked_at = NULL
                    WHERE task_id = ANY(%s)""",
                (list(task_ids),),
            )

    @contextmanager
    def scheduled_cli(self, *scopes):
        with self.database.connect(DISPATCHER) as connection:
            environment = {
                "ENTERPRISEOPS_DISPATCHER_DSN": connection.info.dsn,
                "ENTERPRISEOPS_TASK_QUEUE": QUEUE,
                "ENTERPRISEOPS_TASK_WORKER_URL": WORKER_URL,
                "ENTERPRISEOPS_TASK_INVOKER_EMAIL": INVOKER,
                "ENTERPRISEOPS_RECONCILIATION_SCOPES": json.dumps([
                    {"tenant_id": scope.tenant_id, "environment": scope.environment, "run_id": str(scope.run_id)}
                    for scope in scopes
                ]),
            }
        with (
            patch.dict(os.environ, environment),
            patch.object(sys, "argv", ["cloud_dispatch", "--scheduled", "--limit", "1"]),
            patch("enterpriseops_api.workflows.cloud_dispatch.google.auth.default", return_value=(object(), None)),
            patch("enterpriseops_api.workflows.cloud_dispatch.AuthorizedSession") as session,
            redirect_stdout(StringIO()) as output,
        ):
            session.return_value.__enter__.return_value = self.remote.session
            yield output

    def test_scheduled_cli_recovers_configured_runs_and_respects_batch_limit(self):
        missing = self.accept()
        self.dispatch()
        original = self.submission(missing)[0]
        self.remote.remove(original)
        self.age(missing)
        other = RunScope("contoso-retail", "demo", uuid4())
        pending = [self.accept(other), self.accept(other)]
        unconfigured = [self.accept(replace(self.scope, run_id=uuid4())),
                        self.accept(replace(self.scope, environment="other"))]

        with self.scheduled_cli(self.scope, other) as output:
            main()
            main()
        first, second = (json.loads(line) for line in output.getvalue().splitlines())
        self.assertEqual(first, {"runs": 2, "failed": 0, "checked": 1, "requeued": 1, "exhausted": 0, "submitted": 2})
        self.assertEqual(second, {"runs": 2, "failed": 0, "checked": 0, "requeued": 0, "exhausted": 0, "submitted": 1})
        self.assertEqual(self.submission(missing)[1], 1)
        self.assertNotEqual(self.submission(missing)[0], original)
        self.assertTrue(all(self.submission(task)[0] in self.remote.tasks for task in pending))
        self.assertTrue(all(self.submission(task)[0] is None for task in unconfigured))

    def test_scheduled_failure_in_one_run_still_processes_other_work(self):
        unavailable = self.accept()
        self.dispatch()
        self.age(unavailable)
        previously_submitted = self.submission(unavailable)[0]
        with self.database.connect(ADMIN) as connection:
            unrelated_queue_name = previously_submitted.replace("/queues/", "/queues/unexpected-")
            connection.execute(
                "UPDATE enterpriseops_workflow.dispatch_outbox SET cloud_task_name = %s WHERE task_id = %s",
                (unrelated_queue_name, unavailable),
            )
        other = RunScope("contoso-retail", "demo", uuid4())
        deliverable = self.accept(other)
        with self.scheduled_cli(self.scope, other) as output, redirect_stderr(StringIO()), self.assertRaises(SystemExit) as stopped:
            main()
        self.assertEqual(stopped.exception.code, 1)
        summary = json.loads(output.getvalue())
        self.assertEqual(summary, {"runs": 2, "failed": 1, "checked": 0, "requeued": 0, "exhausted": 0, "submitted": 1})
        self.assertEqual(self.submission(unavailable), (unrelated_queue_name, 0, None, None))
        self.assertIn(self.submission(deliverable)[0], self.remote.tasks)
        self.remote.session.get.assert_not_called()

    def test_migration_retains_existing_queue_task_and_throttles_repeat_lookup(self):
        self.remote.tasks[self.old_name] = {"name": self.old_name}
        self.assertEqual(self.reconcile(self.old_scope), {"checked": 1, "requeued": 0, "exhausted": 0})
        name, generation, checked_at, exhausted_at = self.submission(self.old_task)
        self.assertEqual((name, generation, exhausted_at), (self.old_name, 0, None))
        self.assertIsNotNone(checked_at)
        self.assertEqual(self.reconcile(self.old_scope)["checked"], 0)
        self.assertEqual(self.dispatch(self.old_scope), 0)
        self.remote.session.get.assert_called_once_with(
            f"https://cloudtasks.googleapis.com/v2/{self.old_name}", timeout=7, allow_redirects=False,
        )

    def test_existing_task_does_not_starve_other_rows_in_limited_batch(self):
        live = self.accept()
        missing = self.accept()
        self.assertEqual(self.dispatch(), 2)
        live_name = self.submission(live)[0]
        missing_name = self.submission(missing)[0]
        self.age(live, missing)
        with self.database.connect(ADMIN) as connection:
            connection.execute(
                """UPDATE enterpriseops_workflow.dispatch_outbox
                      SET submitted_at = submitted_at - interval '1 minute' WHERE task_id = %s""",
                (live,),
            )
        self.remote.remove(missing_name)
        self.assertEqual(self.reconcile(limit=1), {"checked": 1, "requeued": 0, "exhausted": 0})
        self.assertIsNotNone(self.submission(live)[2])
        self.assertEqual(self.reconcile(limit=1), {"checked": 1, "requeued": 1, "exhausted": 0})
        self.assertEqual(self.submission(live)[0], live_name)
        self.assertEqual(self.submission(missing), (None, 1, None, None))

    def test_confirmed_loss_reserves_new_name_before_create_and_recovers_lost_reply(self):
        task_id = self.accept()
        self.assertEqual(self.dispatch(), 1)
        original = self.submission(task_id)[0]
        original_body = self.remote.tasks[original]["httpRequest"]["body"]
        self.remote.remove(original)
        self.age(task_id)
        self.assertEqual(self.reconcile()["requeued"], 1)
        self.assertEqual(self.submission(task_id), (None, 1, None, None))
        self.remote.drop_first_reply = True
        with self.assertRaises(QueueUnavailable):
            self.dispatch()
        self.database.stop()
        self.database.start()
        self.assertEqual(self.dispatch(), 1)
        replacement, generation, _, _ = self.submission(task_id)
        self.assertEqual(generation, 1)
        self.assertNotEqual(replacement, original)
        self.assertEqual(self.remote.attempts, [original, replacement, replacement])
        self.assertEqual(self.remote.tasks[replacement]["httpRequest"]["body"], original_body)

    def test_recovery_skips_fresh_active_and_foreign_deliveries(self):
        fresh, active, completed = self.accept(), self.accept(), self.accept()
        foreign_scope = replace(self.scope, environment="other")
        foreign = self.accept(foreign_scope)
        self.dispatch()
        self.dispatch(foreign_scope)
        self.age(active, completed, foreign)
        with self.database.connect(WORKER) as connection:
            claim_task(connection, self.scope, active)
            process_delivery(connection, self.scope, completed, self.evidence)
        self.assertEqual(self.reconcile()["checked"], 0)
        self.remote.session.get.assert_not_called()
        for task_id in (fresh, active, completed, foreign):
            self.assertIsNotNone(self.submission(task_id)[0])

    def test_concurrent_reconcilers_reserve_one_replacement(self):
        task_id = self.accept()
        self.dispatch()
        self.remote.remove(self.submission(task_id)[0])
        self.age(task_id)
        barrier = Barrier(2, timeout=5)

        def observe_absence(*args, **kwargs):
            barrier.wait()
            return self.remote.lookup(*args, **kwargs)

        self.remote.session.get.side_effect = observe_absence
        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(self.reconcile) for _ in range(2)]
            self.assertEqual(sorted(result.result(timeout=10)["requeued"] for result in attempts), [0, 1])
        self.assertEqual(self.submission(task_id), (None, 1, None, None))
        self.assertEqual(self.dispatch(), 1)
        self.assertEqual(self.dispatch(), 0)

    def test_worker_completion_during_lookup_takes_precedence(self):
        task_id = self.accept()
        self.dispatch()
        self.age(task_id)
        original = self.submission(task_id)[0]

        def worker_completes(*args, **kwargs):
            with self.database.connect(WORKER) as connection:
                process_delivery(connection, self.scope, task_id, self.evidence)
            self.remote.remove(original)
            return self.remote.lookup(*args, **kwargs)

        self.remote.session.get.side_effect = worker_completes
        self.assertEqual(self.reconcile(), {"checked": 1, "requeued": 0, "exhausted": 0})
        self.assertEqual(self.submission(task_id), (original, 0, None, None))
        with self.database.connect(WORKER) as connection:
            self.assertEqual(get_task_result(connection, self.scope, task_id).result["outcome"], "found")

    def test_lookup_failure_or_wrong_queue_cannot_requeue_work(self):
        task_id = self.accept()
        self.dispatch()
        self.age(task_id)
        original = self.submission(task_id)
        self.remote.session.get.side_effect = None
        for status, payload in ((403, {}), (503, {}), (404, {}), (200, {"name": "different"})):
            with self.subTest(status=status):
                self.remote.session.get.return_value = queue_response(status, payload)
                with self.assertRaises(QueueUnavailable):
                    self.reconcile()
                self.assertEqual(self.submission(task_id), original)
        self.remote.session.get.reset_mock()
        self.queue = CloudTasksQueue(CloudTasksConfig(QUEUE + "-other", WORKER_URL, INVOKER), self.remote.session)
        with self.assertRaises(QueueUnavailable):
            self.reconcile()
        self.remote.session.get.assert_not_called()
        self.assertEqual(self.submission(task_id), original)

    def test_recovery_cap_persists_for_operator_review(self):
        task_id = self.accept()
        self.dispatch()
        for _ in range(MAX_REPLACEMENTS):
            self.remote.remove(self.submission(task_id)[0])
            self.age(task_id)
            self.assertEqual(self.reconcile()["requeued"], 1)
            self.assertEqual(self.dispatch(), 1)
        self.remote.remove(self.submission(task_id)[0])
        self.age(task_id)
        self.assertEqual(self.reconcile(), {"checked": 1, "requeued": 0, "exhausted": 1})
        _, generation, _, exhausted_at = self.submission(task_id)
        self.assertEqual(generation, MAX_REPLACEMENTS)
        self.assertIsNotNone(exhausted_at)
        self.assertEqual(self.reconcile()["checked"], 0)
        self.assertEqual(self.dispatch(), 0)
