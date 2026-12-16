from base64 import b64decode
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
from secrets import token_urlsafe
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier, Lock
from time import time
import unittest
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
import httpx2
import jwt
from psycopg.conninfo import make_conninfo
from psycopg.errors import InsufficientPrivilege
from requests import ConnectionError, Response, Session

from enterpriseops_api.workflows.cloud_dispatch import CloudTasksConfig, CloudTasksQueue, QueueUnavailable, dispatch_pending, reconcile_pending
from enterpriseops_api.integrations.incident_deployments import IncidentDeploymentReader
from enterpriseops_api.main import create_app
from enterpriseops_api.simulation.seed import seed
from enterpriseops_api.simulation.simulator import RollbackProposal, execute_queued_rollback, publish_rollback
from enterpriseops_api.workflows.worker_http import GOOGLE_ISSUER, WorkerConfig, create_worker_app
from enterpriseops_api.workflows.workflow_delivery import WORKER_PATH
from enterpriseops_api.workflows.workflow_intake import RunScope, accept_task, claim_task, get_task_result
from enterpriseops_api.workflows.workflow_worker import process_delivery
from test_github_deployments import DEPLOYMENT as GITHUB_DEPLOYMENT
from test_identity_sessions import bearer, fixture_key_set
from test_workflow_delivery import DEPLOYMENT_READ
from test_workflow_intake import (
    ADMIN, APPROVAL_API, DISPATCHER, POSTGRES_AVAILABLE, ROLLBACK_WORKER, RUNTIME, SIMULATOR, WORKER, temporary_postgres,
)


QUEUE = "projects/fixture-project/locations/us-west1/queues/workflow"
INVOKER = "tasks-invoker@fixture-project.iam.gserviceaccount.com"
SUBJECT = "100000000000000000001"
WORKER_URL = "https://worker.example"


def queue_response(status, payload):
    response = Response()
    response.status_code = status
    response._content = json.dumps(payload).encode()
    # Closing a synthetic response must not touch a network socket.
    response._content_consumed = True
    return response


class FixtureQueue:
    def __init__(self):
        self.session = Mock(spec=Session)
        self.session.post.side_effect = self.create
        self.session.get.side_effect = self.lookup
        self.tasks = {}
        self.deleted = set()
        self.attempts = []
        self.drop_first_reply = False

    def create(self, url, *, json, timeout, allow_redirects):
        task = json["task"]
        name = task["name"]
        self.attempts.append(name)
        if name in self.tasks or name in self.deleted:
            return queue_response(409, {"error": {"status": "ALREADY_EXISTS"}})
        self.tasks[name] = task
        if self.drop_first_reply:
            self.drop_first_reply = False
            raise ConnectionError()
        return queue_response(200, {"name": name})

    def lookup(self, url, *, timeout, allow_redirects):
        name = url.removeprefix("https://cloudtasks.googleapis.com/v2/")
        if name in self.tasks:
            return queue_response(200, {"name": name})
        return queue_response(404, {"error": {"status": "NOT_FOUND"}})

    def remove(self, name):
        del self.tasks[name]
        self.deleted.add(name)


@unittest.skipUnless(POSTGRES_AVAILABLE, "Requires local PostgreSQL tools and a non-root Unix account")
class CloudDeliveryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.database = cls.enterClassContext(temporary_postgres(simulator=True))
        cls.old_scope = RunScope("northstar-commerce", "demo", uuid4())
        with cls.database.connect() as connection:
            cls.old_task = accept_task(connection, cls.old_scope, uuid4(), DEPLOYMENT_READ).task_id
        cls.database.migrate_cloud_dispatch()
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.jwks = cls.enterClassContext(fixture_key_set(cls.key))
        cls.evidence = Path(cls.enterClassContext(TemporaryDirectory())) / "evidence.sqlite3"
        seed(cls.evidence)
        cls.worker_config = WorkerConfig(cls.dsn(WORKER), WORKER_URL, SUBJECT, cls.evidence)
        cls.worker = cls.enterClassContext(TestClient(create_worker_app(cls.worker_config, jwks_url=cls.jwks)))

    @classmethod
    def dsn(cls, role):
        return make_conninfo(host=str(cls.database.socket_dir), dbname="postgres", user=role)

    def setUp(self):
        self.scope = RunScope("northstar-commerce", "demo", uuid4())
        self.remote = FixtureQueue()
        self.queue = CloudTasksQueue(CloudTasksConfig(QUEUE, WORKER_URL + "/", INVOKER), self.remote.session)

    def submit(self, scope=None):
        with self.database.connect() as connection:
            return accept_task(connection, scope or self.scope, uuid4(), DEPLOYMENT_READ).task_id

    def dispatch(self, scope=None, limit=10):
        with self.database.connect(DISPATCHER) as connection:
            return dispatch_pending(connection, scope or self.scope, self.queue, limit=limit)

    def submission(self, task_id):
        with self.database.connect(ADMIN) as connection:
            return connection.execute(
                "SELECT cloud_task_name, submitted_at FROM enterpriseops_workflow.dispatch_outbox WHERE task_id = %s",
                (task_id,),
            ).fetchone()

    def token(self, *, key=None, **overrides):
        now = int(time())
        claims = {
            "iss": GOOGLE_ISSUER, "aud": WORKER_URL, "sub": SUBJECT,
            "azp": SUBJECT, "iat": now - 1, "exp": now + 300,
        }
        return jwt.encode(claims | overrides, key or self.key, algorithm="RS256", headers={"kid": "review-key"})

    def body(self, task_id, scope=None):
        scope = scope or self.scope
        return {
            "tenant_id": scope.tenant_id, "environment": scope.environment,
            "run_id": str(scope.run_id), "task_id": str(task_id),
        }

    def test_github_incident_task_queues_retries_and_commits_the_configured_page(self):
        bindings = json.dumps([{
            "tenant_id": self.scope.tenant_id, "environment": self.scope.environment, "incident_id": "INC-1042",
            "repository": "fixture-owner/demo", "github_environment": GITHUB_DEPLOYMENT["environment"],
        }])
        settings = {"ENTERPRISEOPS_GITHUB_DEPLOYMENT_SOURCES": bindings, "ENTERPRISEOPS_INTAKE_DSN": self.dsn(RUNTIME)}
        command = [
            sys.executable, "-m", "enterpriseops_api.integrations.incident_deployments", "--tenant", self.scope.tenant_id,
            "--environment", self.scope.environment, "--run-id", str(self.scope.run_id), "--operation-id",
            str(uuid4()), "--incident-id", "INC-1042", "--page", "2",
        ]
        queued = json.loads(subprocess.check_output(command, env=os.environ | settings, timeout=10))
        self.assertEqual(queued, json.loads(subprocess.check_output(command, env=os.environ | settings, timeout=10)))
        self.assertEqual(self.dispatch(), 1)
        name, = self.remote.tasks
        payload = json.loads(b64decode(self.remote.tasks[name]["httpRequest"]["body"]))
        task_id = UUID(queued["task_id"])
        self.assertEqual(payload, self.body(task_id))
        with patch.dict(os.environ, settings | {"ENTERPRISEOPS_GITHUB_TOKEN": "fixture-github-token"}):
            config = replace(self.worker_config, github_reader=IncidentDeploymentReader.from_environment())

        requested = []

        def github(request):
            requested.append(request)
            if len(requested) == 1:
                return httpx2.Response(503)
            return httpx2.Response(200, json=[GITHUB_DEPLOYMENT],
                                   headers={"Link": '<https://example.invalid>; rel="next"'})

        headers = bearer(self.token())
        with (
            TestClient(create_worker_app(config, jwks_url=self.jwks)) as worker,
            patch("enterpriseops_api.integrations.incident_deployments.Client",
                  side_effect=lambda **kwargs: httpx2.Client(transport=httpx2.MockTransport(github), **kwargs)),
        ):
            self.assertEqual(worker.post(WORKER_PATH, json=payload, headers=headers).status_code, 503)
            with self.database.connect(WORKER) as connection:
                self.assertIsNone(get_task_result(connection, self.scope, task_id))
            with self.database.connect(ADMIN) as connection:
                connection.execute(
                    "UPDATE enterpriseops_workflow.dispatch_outbox SET lease_expires_at = now() WHERE task_id = %s",
                    (task_id,),
                )
            self.assertEqual(worker.post(WORKER_PATH, json=payload, headers=headers).status_code, 204)
            self.assertEqual(worker.post(WORKER_PATH, json=payload, headers=headers).status_code, 204)
        self.assertEqual(len(requested), 2)
        for request in requested:
            self.assertEqual(str(request.url.copy_with(query=None)), "https://api.github.com/repos/fixture-owner/demo/deployments")
            self.assertEqual(request.url.params["page"], "2")
        with self.database.connect(WORKER) as connection:
            stored = get_task_result(connection, self.scope, task_id)
        self.assertEqual(stored.result["outcome"], "found")
        self.assertEqual(stored.result["deployments"]["records"][0]["sha"], GITHUB_DEPLOYMENT["sha"])
        self.assertEqual(stored.result["deployments"]["next_page"], 3)
        self.assertNotIn("fixture-github-token", str(stored.result))

    def test_lost_create_reply_reuses_named_task_after_database_restart(self):
        self.remote.drop_first_reply = True
        with self.assertRaises(QueueUnavailable):
            self.dispatch(self.old_scope)
        self.assertEqual(self.submission(self.old_task), (None, None))
        self.database.stop()
        self.database.start()
        self.assertEqual(self.dispatch(self.old_scope), 1)
        self.assertEqual(self.dispatch(self.old_scope), 0)
        name, = self.remote.tasks
        self.assertEqual(self.remote.attempts, [name, name])
        self.assertEqual(self.submission(self.old_task)[0], name)
        self.assertIsNotNone(self.submission(self.old_task)[1])
        task = self.remote.tasks[name]
        self.assertEqual(task["dispatchDeadline"], "45s")
        request = task["httpRequest"]
        self.assertEqual(request["httpMethod"], "POST")
        self.assertEqual(request["url"], WORKER_URL + WORKER_PATH)
        self.assertEqual(request["oidcToken"], {"serviceAccountEmail": INVOKER, "audience": WORKER_URL})
        self.assertEqual(json.loads(b64decode(request["body"])), self.body(self.old_task, self.old_scope))
        self.assertEqual(self.remote.session.post.call_args.args[0], f"https://cloudtasks.googleapis.com/v2/{QUEUE}/tasks")
        self.assertFalse(self.remote.session.post.call_args.kwargs["allow_redirects"])

    def test_denied_or_ambiguous_queue_responses_leave_the_delivery_pending(self):
        task_id = self.submit()
        for status, payload in (
            (403, {}), (429, {}), (503, {}), (409, {"error": {"status": "ABORTED"}}),
            (200, {"name": "different-task"}),
        ):
            with self.subTest(status=status):
                self.remote.session.post.side_effect = None
                self.remote.session.post.return_value = queue_response(status, payload)
                with self.assertRaises(QueueUnavailable):
                    self.dispatch()
                self.assertEqual(self.submission(task_id), (None, None))
        self.remote.session.post.side_effect = self.remote.create
        self.assertEqual(self.dispatch(), 1)

    def test_concurrent_dispatchers_confirm_the_same_queue_task(self):
        task_id = self.submit()
        ready = Barrier(2, timeout=5)
        lock = Lock()

        def submit_to_queue(*args, **kwargs):
            ready.wait()
            with lock:
                return self.remote.create(*args, **kwargs)

        self.remote.session.post.side_effect = submit_to_queue
        with ThreadPoolExecutor(max_workers=2) as workers:
            attempts = [workers.submit(self.dispatch) for _ in range(2)]
            self.assertEqual([attempt.result(timeout=10) for attempt in attempts], [1, 1])
        name, = self.remote.tasks
        self.assertEqual(self.remote.attempts, [name, name])
        self.assertEqual(self.submission(task_id)[0], name)
        self.assertEqual(self.dispatch(), 0)

    def test_dispatcher_respects_scope_batch_size_and_database_grants(self):
        own_first, own_second = self.submit(), self.submit()
        foreign = self.submit(replace(self.scope, tenant_id="contoso-retail"))
        completed = self.submit()
        with self.database.connect(WORKER) as connection:
            process_delivery(connection, self.scope, completed, self.evidence)
            with self.assertRaises(InsufficientPrivilege):
                connection.execute("UPDATE enterpriseops_workflow.dispatch_outbox SET cloud_task_name = 'changed'")
        self.assertEqual(self.dispatch(limit=1), 1)
        self.assertEqual(self.dispatch(limit=1), 1)
        self.assertEqual(self.dispatch(), 0)
        self.assertEqual(
            {json.loads(b64decode(task["httpRequest"]["body"]))["task_id"] for task in self.remote.tasks.values()},
            {str(own_first), str(own_second)},
        )
        self.assertEqual(self.submission(foreign), (None, None))
        self.assertEqual(self.submission(completed), (None, None))
        with self.database.connect(DISPATCHER) as connection:
            for query in (
                "SELECT request FROM enterpriseops_workflow.accepted_tasks",
                "SELECT result FROM enterpriseops_workflow.dispatch_outbox",
                "UPDATE enterpriseops_workflow.dispatch_outbox SET lease_version = 0",
            ):
                with self.assertRaises(InsufficientPrivilege):
                    connection.execute(query)

    def test_worker_authenticates_service_account_and_checks_delivery_scope(self):
        task_id = self.submit()
        cases = (
            ({"X-CloudTasks-TaskName": "fixture"}, 401),
            (bearer(self.token(key=self.other_key)), 401),
            (bearer(self.token(iss="https://unrelated.example")), 401),
            (bearer(self.token(aud="https://unrelated.example")), 401),
            (bearer(self.token(azp="other")), 401),
            (bearer(self.token(exp=int(time()) - 1)), 401),
            (bearer(self.token(sub="100000000000000000002")), 403),
        )
        for headers, status in cases:
            with self.subTest(status=status):
                self.assertEqual(self.worker.post(WORKER_PATH, json=self.body(task_id), headers=headers).status_code, status)
        headers = bearer(self.token())
        foreign = replace(self.scope, environment="other")
        self.assertEqual(self.worker.post(WORKER_PATH, json=self.body(task_id, foreign), headers=headers).status_code, 409)
        with self.database.connect(WORKER) as connection:
            self.assertIsNone(get_task_result(connection, self.scope, task_id))
            self.assertEqual(claim_task(connection, self.scope, task_id).version, 1)

    def test_worker_retries_active_lease_and_acknowledges_committed_result_on_replay(self):
        task_id = self.submit()
        with self.database.connect(WORKER) as connection:
            claim_task(connection, self.scope, task_id)
        body, headers = self.body(task_id), bearer(self.token())
        self.assertEqual(self.worker.post(WORKER_PATH, json=body, headers=headers).status_code, 409)
        with self.database.connect(ADMIN) as connection:
            connection.execute(
                """UPDATE enterpriseops_workflow.dispatch_outbox
                      SET lease_expires_at = statement_timestamp() - interval '1 second' WHERE task_id = %s""",
                (task_id,),
            )
        self.assertEqual(self.worker.post(WORKER_PATH, json=body, headers=headers).status_code, 204)
        with self.database.connect(WORKER) as connection:
            saved = get_task_result(connection, self.scope, task_id)
            self.assertEqual(saved.result["outcome"], "found")
        replay = self.worker.post(WORKER_PATH, json=body, headers=headers)
        self.assertEqual(replay.status_code, 204)
        self.assertEqual(replay.content, b"")
        with self.database.connect(WORKER) as connection:
            self.assertEqual(get_task_result(connection, self.scope, task_id), saved)

    def test_replacement_recovers_an_approved_rollback_committed_before_acknowledgment(self):
        proposer, approver, executor, verifier = (uuid4() for _ in range(4))
        proposal = RollbackProposal(
            action_id=uuid4(), version=1, operation_id=uuid4(), service_id="checkout-api",
            expected_revision=1, expected_release="v2.8.1", rollback_release="v2.8.0",
            evidence_refs=("deployment-INC-1042", "deployment-records/northstar-commerce/checkout-api@v2.8.1"),
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        token = token_urlsafe(32)
        with self.database.connect(ADMIN) as connection:
            connection.execute(
                """INSERT INTO enterpriseops_workflow.simulator_permissions
                           (tenant_id, environment, run_id, principal_id, permission)
                   VALUES (%s, %s, %s, %s, 'propose'), (%s, %s, %s, %s, 'approve'),
                          (%s, %s, %s, %s, 'execute'), (%s, %s, %s, %s, 'verify')""",
                (*self.scope.key, proposer, *self.scope.key, approver,
                 *self.scope.key, executor, *self.scope.key, verifier),
            )
            connection.execute(
                """INSERT INTO enterpriseops_workflow.simulator_deployments
                           (tenant_id, environment, run_id, service_id, release, rollback_release,
                            revision, healthy, rollback_healthy)
                   VALUES (%s, %s, %s, 'checkout-api', 'v2.8.1', 'v2.8.0', 1, false, true)""",
                self.scope.key,
            )
            connection.execute(
                """INSERT INTO enterpriseops_workflow.approval_run_sessions
                           (token_digest, tenant_id, environment, run_id, principal_id, expires_at)
                   VALUES (%s, %s, %s, %s, %s, statement_timestamp() + interval '5 minutes')""",
                (sha256(token.encode()).digest(), *self.scope.key, approver),
            )
        with self.database.connect(SIMULATOR) as connection:
            fingerprint = publish_rollback(connection, self.scope, proposer, proposal)
        path = f"/v1/approval-runs/{self.scope.run_id}/proposals/{proposal.action_id}"
        config = replace(
            self.worker_config, dsn=self.dsn(ROLLBACK_WORKER), rollback_executor=executor, rollback_verifier=verifier,
            evidence_database=self.evidence.with_name("unavailable.sqlite3"),
        )
        with TestClient(create_app(self.evidence, approval_dsn=self.dsn(APPROVAL_API))) as api:
            decided = api.post(
                path + "/decision", headers=bearer(token),
                json={"version": proposal.version, "fingerprint": fingerprint, "decision": "approved"},
            )
            self.assertEqual(decided.status_code, 200)
            task_id = UUID(decided.json()["task_id"])
            self.assertEqual(self.dispatch(), 1)
            original_name, = self.remote.tasks

            # The original worker applied the change and stopped before recording its result.
            with self.database.connect(ROLLBACK_WORKER) as connection:
                lease = claim_task(connection, self.scope, task_id)
                execute_queued_rollback(connection, self.scope, executor, lease, evidence_database=self.evidence)
                self.assertIsNone(get_task_result(connection, self.scope, task_id))
            self.remote.remove(original_name)
            with self.database.connect(ADMIN) as connection:
                connection.execute(
                    """UPDATE enterpriseops_workflow.dispatch_outbox
                          SET lease_expires_at = statement_timestamp() - interval '1 second',
                              submitted_at = statement_timestamp() - interval '3 minutes'
                        WHERE task_id = %s""",
                    (task_id,),
                )
            with self.database.connect(DISPATCHER) as connection:
                self.assertEqual(reconcile_pending(connection, self.scope, self.queue)["requeued"], 1)
            self.assertEqual(self.dispatch(), 1)
            queued, = self.remote.tasks.values()
            body = b64decode(queued["httpRequest"]["body"])
            with TestClient(create_worker_app(config, jwks_url=self.jwks)) as worker:
                headers = bearer(self.token()) | {"Content-Type": "application/json"}
                for _ in range(2):
                    self.assertEqual(worker.post(WORKER_PATH, content=body, headers=headers).status_code, 204)
            delivery = api.get(path, headers=bearer(token)).json()["delivery"]
            self.assertEqual(delivery["outcome"], "verified")
            self.assertEqual(delivery["verification"]["observed_release"], "v2.8.0")
            self.assertEqual(delivery["verification"]["observed_revision"], 2)
        with self.database.connect(ADMIN) as connection:
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM enterpriseops_workflow.rollback_receipts WHERE run_id = %s",
                (self.scope.run_id,),
            ).fetchone(), (1,))
