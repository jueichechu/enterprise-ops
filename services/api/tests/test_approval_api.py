from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
from secrets import token_urlsafe
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo
from psycopg.errors import InsufficientPrivilege, LockNotAvailable

from enterpriseops_api.simulation.deployments import deployment_record_id
from enterpriseops_api.integrations.github_deployments import GitHubSource
from enterpriseops_api.integrations.incident_deployments import INCIDENT_READ, IncidentDeploymentRead
from enterpriseops_api.main import create_app
from enterpriseops_api.simulation.seed import seed
from enterpriseops_api.simulation.simulator import (
    RollbackProposal, decide_rollback, execute_queued_rollback, publish_rollback, revoke_rollback,
)
from enterpriseops_api.workflows.workflow_intake import LeaseLost, RunScope, accept_task, claim_task, complete_task, get_task_result
from enterpriseops_api.workflows.workflow_worker import process_delivery
from test_workflow_intake import (
    ADMIN, APPROVAL_API, POSTGRES_AVAILABLE, PROPOSAL_API, ROLLBACK_WORKER, SIMULATOR, temporary_postgres,
)


@unittest.skipUnless(POSTGRES_AVAILABLE, "Requires local PostgreSQL tools and a non-root Unix account")
class ApprovalApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.database = cls.enterClassContext(temporary_postgres(simulator=True))
        dsn = make_conninfo(host=str(cls.database.socket_dir), dbname="postgres", user=APPROVAL_API)
        cls.client = cls.enterClassContext(TestClient(create_app(Path("unused.sqlite3"), approval_dsn=dsn)))

    def setUp(self):
        self.scope = RunScope("northstar-commerce", "demo", uuid4())
        self.proposer, self.approver = uuid4(), uuid4()
        self.executor, self.verifier = uuid4(), uuid4()
        self.proposal = RollbackProposal(
            action_id=uuid4(), version=1, operation_id=uuid4(), service_id="checkout-api",
            expected_revision=1, expected_release="v2.8.1", rollback_release="v2.8.0",
            evidence_refs=("deployment-INC-1042",),
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        with self.database.connect(ADMIN) as connection:
            connection.execute(
                """INSERT INTO enterpriseops_workflow.simulator_permissions
                           (tenant_id, environment, run_id, principal_id, permission)
                   VALUES (%s, %s, %s, %s, 'propose'), (%s, %s, %s, %s, 'approve'),
                          (%s, %s, %s, %s, 'execute'), (%s, %s, %s, %s, 'verify')""",
                (*self.scope.key, self.proposer, *self.scope.key, self.approver,
                 *self.scope.key, self.executor, *self.scope.key, self.verifier),
            )
            connection.execute(
                """INSERT INTO enterpriseops_workflow.simulator_deployments
                           (tenant_id, environment, run_id, service_id, release, rollback_release,
                            revision, healthy, rollback_healthy)
                   VALUES (%s, %s, %s, 'checkout-api', 'v2.8.1', 'v2.8.0', 1, false, true)""",
                self.scope.key,
            )
        with self.database.connect(SIMULATOR) as connection:
            self.fingerprint = publish_rollback(connection, self.scope, self.proposer, self.proposal)
        self.path = f"/v1/approval-runs/{self.scope.run_id}/proposals/{self.proposal.action_id}"
        self.body = {"version": 1, "fingerprint": self.fingerprint, "decision": "approved"}

    def credentials(self, *, principal=None, scope=None, expired=False, revoked=False):
        token = token_urlsafe(32)
        scope = scope or self.scope
        now = datetime.now(timezone.utc)
        expires = now + timedelta(minutes=-1 if expired else 5)
        with self.database.connect(ADMIN) as connection:
            connection.execute(
                """INSERT INTO enterpriseops_workflow.approval_run_sessions
                           (token_digest, tenant_id, environment, run_id, principal_id, expires_at, revoked_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                (sha256(token.encode()).digest(), *scope.key, principal or self.approver, expires,
                 now if revoked else None),
            )
        return {"Authorization": f"Bearer {token}"}

    def test_runbook_rechecks_scope_and_revocation_before_releasing_content(self):
        from enterpriseops_api.integrations.gcs_runbooks import RunbookSource
        from enterpriseops_demo.runbooks import fixture_runbook

        key = (self.scope.tenant_id, self.scope.environment, "INC-1042")
        sources = {key: RunbookSource("demo-northstar", "checkout.md")}
        dsn = make_conninfo(host=str(self.database.socket_dir), dbname="postgres", user=APPROVAL_API)
        headers = self.credentials()
        reads = []
        revoke = False

        def read(source):
            reads.append(source)
            if revoke:
                token = headers["Authorization"].split()[1]
                with self.database.connect(ADMIN) as admin:
                    admin.execute("""UPDATE enterpriseops_workflow.approval_run_sessions
                                     SET revoked_at = now() WHERE token_digest = %s""",
                                 (sha256(token.encode()).digest(),))
            return fixture_runbook(source)

        client = self.enterContext(TestClient(create_app(Path("unused.sqlite3"), approval_dsn=dsn,
            runbook_sources=sources, runbook_reader=read, runbook_origin="synthetic")))
        endpoint = self.path + "/runbook"
        self.assertEqual(client.get(endpoint).status_code, 401)
        self.assertEqual(client.get(endpoint.replace(str(self.scope.run_id), str(uuid4())), headers=headers).status_code, 401)
        self.assertEqual(client.get(endpoint.replace(str(self.proposal.action_id), str(uuid4())), headers=headers).status_code, 404)
        self.assertEqual(reads, [])
        response = client.get(endpoint, headers=headers)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.json()["evidence"]["version"]["name"], "checkout.md")
        self.assertEqual(reads, [sources[key]])
        revoke = True
        response = client.get(endpoint, headers=headers)
        self.assertEqual(response.status_code, 401)
        self.assertNotIn("Checkout recovery", response.text)
        self.assertEqual(len(reads), 2)

    def test_runbook_version_gates_approval_and_worker_effect(self):
        from enterpriseops_demo.runbooks import demo_policy
        from enterpriseops_api.incidents.runbook_policy import RunbookPolicy, runbook_reference

        policy = demo_policy()
        source = policy.sources[(self.scope.tenant_id, "demo", "INC-1042")]
        pin = runbook_reference(policy.reader(source))
        evidence_db = Path(self.enterContext(TemporaryDirectory())) / "ledger.sqlite3"
        seed(evidence_db)
        refs = (*self.proposal.evidence_refs, deployment_record_id(self.scope.tenant_id, "checkout-api", "v2.8.1"), pin)
        proposal = self.proposal.model_copy(update={"version": 2, "evidence_refs": refs})
        with self.database.connect(SIMULATOR) as connection:
            fingerprint = publish_rollback(connection, self.scope, self.proposer, proposal)
        current = policy.reader(source)
        changed = current.model_copy(update={"version": current.version.model_copy(update={"generation": "2"})})
        reading = changed
        reader = RunbookPolicy(policy.sources, lambda _: reading)
        dsn = make_conninfo(host=str(self.database.socket_dir), dbname="postgres", user=APPROVAL_API)
        client = self.enterContext(TestClient(create_app(evidence_db, approval_dsn=dsn,
            runbook_sources=reader.sources, runbook_reader=reader.reader)))
        headers = self.credentials()
        body = {"version": 2, "fingerprint": fingerprint, "decision": "approved"}
        denied = client.post(self.path + "/decision", headers=headers, json=body)
        self.assertEqual(denied.status_code, 424)
        self.assertIsNone(client.get(self.path, headers=headers).json()["decision"])
        reading = current
        approved = client.post(self.path + "/decision", headers=headers, json=body)
        self.assertEqual(approved.status_code, 200, approved.text)
        reading = changed
        with self.database.connect(ROLLBACK_WORKER) as worker:
            result = process_delivery(worker, self.scope, UUID(approved.json()["task_id"]), evidence_db,
                                      rollback_executor=self.executor, rollback_verifier=self.verifier, runbooks=reader)
        self.assertEqual(result.result["outcome"], "blocked")
        self.assertEqual(client.get(self.path, headers=headers).json()["delivery"]["runbook_block"],
                         denied.json()["detail"])
        self.assertEqual(self.target(), ("v2.8.1", 1, 0))

    def test_delegation_replay_requires_current_grant_and_same_proposal(self):
        supervisor = uuid4()
        headers = self.credentials(principal=supervisor)
        endpoint = self.path + "/incident-delegations"
        request = {"operation_id": str(uuid4())}

        def submit():
            return self.client.post(endpoint, headers=headers, json=request)

        self.assertEqual(submit().status_code, 403)
        with self.database.connect(ADMIN) as admin:
            admin.execute("INSERT INTO enterpriseops_workflow.incident_supervisors VALUES (%s,%s,%s,%s)",
                          (*self.scope.key, supervisor))
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: submit(), range(4)))
        self.assertEqual([r.status_code for r in results], [200] * 4)
        receipt = results[0].json()
        self.assertTrue(all(r.json() == receipt for r in results))
        self.assertEqual(receipt["fingerprint"], self.fingerprint)
        self.assertEqual(receipt["operation_id"], request["operation_id"])
        self.assertEqual(self.client.post(endpoint, headers=self.credentials(), json=request).status_code, 403)
        with self.database.connect(SIMULATOR) as proposer:
            publish_rollback(proposer, self.scope, self.proposer, self.proposal.model_copy(update={"version": 2}))
        self.assertEqual(submit().status_code, 409)
        with self.database.connect(ADMIN) as admin:
            admin.execute("DELETE FROM enterpriseops_workflow.incident_supervisors WHERE run_id=%s", (self.scope.run_id,))
        self.assertEqual(submit().status_code, 403)

    def test_saved_readiness_scope_history_and_retry(self):
        from enterpriseops_api.readiness.run_readiness import save_report

        report = {"tenant": self.scope.tenant_id, "environment": self.scope.environment,
                  "table": {"tableId": "checkout"}, "source": "synthetic", "etag": "v1", "checks": []}
        assessment = uuid4()
        endpoint = self.path + "/readiness"
        headers = self.credentials()
        self.assertEqual(self.client.get(endpoint, headers=headers).json(), [])
        with self.database.connect(ADMIN) as writer:
            save_report(writer, self.scope.run_id, self.proposal.action_id, assessment, report)
            save_report(writer, self.scope.run_id, self.proposal.action_id, assessment, report)
            with self.assertRaises(ValueError):
                save_report(writer, self.scope.run_id, self.proposal.action_id, assessment, report | {"etag": "v2"})
            save_report(writer, self.scope.run_id, self.proposal.action_id, uuid4(), report | {"etag": "v2"})
        response = self.client.get(endpoint, headers=headers)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual([item["etag"] for item in response.json()], ["v2", "v1"])
        self.assertEqual(self.client.get(endpoint).status_code, 401)
        self.assertEqual(self.client.get(endpoint, headers=self.credentials(revoked=True)).status_code, 401)
        self.assertEqual(self.client.get(endpoint.replace(str(self.scope.run_id), str(uuid4())), headers=headers).status_code, 401)
        self.assertEqual(self.client.get(endpoint.replace(str(self.proposal.action_id), str(uuid4())), headers=headers).status_code, 404)

    def test_session_reads_exact_proposal_and_records_replayable_decision(self):
        headers = self.credentials()
        proposal = self.client.get(self.path, headers=headers)
        self.assertEqual(proposal.status_code, 200)
        self.assertEqual(proposal.headers["cache-control"], "no-store")
        self.assertEqual(proposal.json()["tenant_id"], self.scope.tenant_id)
        self.assertTrue(proposal.json()["can_decide"])
        self.assertEqual(proposal.json()["fingerprint"], self.fingerprint)
        self.assertEqual(proposal.json()["proposal"]["rollback_release"], "v2.8.0")
        self.assertIsNone(proposal.json()["decision"])
        first = self.client.post(self.path + "/decision", headers=headers, json=self.body)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["decision"], "approved")
        task_id = UUID(first.json()["task_id"])
        replay = self.client.post(self.path + "/decision", headers=headers, json=self.body)
        self.assertEqual(replay.json(), first.json())
        view = self.client.get(self.path, headers=headers).json()
        self.assertEqual(view["decision"], first.json())
        self.assertEqual(view["delivery"], {"outcome": "queued", "verification": None})
        with self.database.connect(ADMIN) as connection:
            stored = connection.execute(
                "SELECT approver_id FROM enterpriseops_workflow.rollback_decisions WHERE run_id = %s",
                (self.scope.run_id,),
            ).fetchall()
        self.assertEqual(stored, [(self.approver,)])
        self.assertEqual(self.database.dispatch_count(task_id), 1)
        self.assertEqual(self.target(), ("v2.8.1", 1, 0))

    def test_missing_unknown_expired_revoked_and_wrong_run_tokens_are_denied(self):
        for headers in (
            {}, {"Authorization": f"Bearer {token_urlsafe(32)}"}, self.credentials(expired=True),
            self.credentials(revoked=True),
            self.credentials(scope=RunScope(self.scope.tenant_id, self.scope.environment, uuid4())),
        ):
            with self.subTest(has_credentials=bool(headers)):
                result = self.client.get(self.path, headers=headers)
                self.assertEqual(result.status_code, 401)
                self.assertEqual(result.headers["www-authenticate"], "Bearer")
                self.assertEqual(result.headers["cache-control"], "no-store")
                self.assertEqual(
                    self.client.post(self.path + "/decision", headers=headers, json=self.body).status_code, 401,
                )

    def test_release_evidence_requires_the_exact_run_and_proposal_binding(self):
        directory = self.enterContext(TemporaryDirectory())
        evidence_db = Path(directory) / "evidence.sqlite3"
        seed(evidence_db)
        dsn = make_conninfo(host=str(self.database.socket_dir), dbname="postgres", user=APPROVAL_API)
        client = self.enterContext(TestClient(create_app(evidence_db, approval_dsn=dsn)))
        path, headers = self.path + "/release-evidence", self.credentials()
        self.assertIsNone(client.get(path, headers=headers).json())

        reference = deployment_record_id(self.scope.tenant_id, self.proposal.service_id, self.proposal.expected_release)
        proposal = self.proposal.model_copy(update={"version": 2, "evidence_refs": (*self.proposal.evidence_refs, reference)})
        with self.database.connect(SIMULATOR) as connection:
            fingerprint = publish_rollback(connection, self.scope, self.proposer, proposal)

        response = client.get(path, headers=headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(client.get(self.path, headers=headers).json()["release_evidence_blocked"])
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.json()["proposal_fingerprint"], fingerprint)
        record = response.json()["evidence"]
        self.assertEqual((record["customerId"], record["incidentId"], record["sourceRecordId"]),
                         ("northstar-commerce", "INC-1042", reference))
        self.assertEqual((record["detail"]["deployedRelease"], record["detail"]["previousRelease"]), ("v2.8.1", "v2.8.0"))
        self.assertEqual(client.get(path).status_code, 401)
        foreign = self.credentials(scope=replace(self.scope, tenant_id="contoso-retail"))
        self.assertEqual(client.get(path, headers=foreign).status_code, 404)
        self.assertEqual(client.get(path, headers=self.credentials(revoked=True)).status_code, 401)

        with closing(sqlite3.connect(evidence_db)) as store, store:
            store.execute("UPDATE deployments SET payload = json_set(payload, '$.detail.previousRelease', 'v2.7.9') "
                          "WHERE customer_id = 'northstar-commerce' AND incident_id = 'INC-1042'")
        mismatched = client.get(path, headers=headers)
        self.assertEqual(mismatched.status_code, 503)
        self.assertEqual(mismatched.headers["cache-control"], "no-store")
        self.assertNotIn("v2.7.9", mismatched.text)
        decision_path = self.path + "/decision"
        body = {"version": proposal.version, "fingerprint": fingerprint, "decision": "approved"}
        self.assertEqual(client.post(decision_path, headers=headers, json=body).status_code, 412)
        view = client.get(self.path, headers=headers).json()
        self.assertTrue(view["can_decide"])
        self.assertTrue(view["release_evidence_blocked"])
        self.assertIsNone(view["decision"])
        evidence_db.unlink()
        self.assertEqual(client.post(decision_path, headers=headers, json=body).status_code, 412)
        with self.database.connect(ADMIN) as admin:
            task = admin.execute("SELECT task_id FROM enterpriseops_workflow.accepted_tasks WHERE run_id = %s",
                                 (self.scope.run_id,)).fetchone()
        self.assertIsNone(task)

        seed(evidence_db)
        approved = client.post(decision_path, headers=headers, json=body)
        self.assertEqual(approved.status_code, 200, approved.text)
        task_id = UUID(approved.json()["task_id"])
        self.assertEqual(self.database.dispatch_count(task_id), 1)
        evidence_db.unlink()
        self.assertEqual(client.post(decision_path, headers=headers, json=body).json(), approved.json())
        seed(evidence_db)
        with closing(sqlite3.connect(evidence_db)) as store, store:
            store.execute("UPDATE deployments SET payload = json_set(payload, '$.detail.deployedRelease', 'v2.8.2') "
                          "WHERE customer_id = 'northstar-commerce' AND incident_id = 'INC-1042'")
        blocked = self.process(task_id, evidence_db)
        self.assertEqual(blocked.result, {
            "outcome": "blocked",
            "reason": "The release evidence does not match the proposal.",
            "reason_code": "release_evidence_mismatch",
        })
        self.assertEqual(self.target(), ("v2.8.1", 1, 0))
        seed(evidence_db)
        self.assertEqual(self.process(task_id, evidence_db), blocked)

        def assert_block_projection():
            self.assertEqual(client.get(self.path, headers=headers).json()["delivery"], {
                "outcome": "blocked", "verification": None, "reason_code": "release_evidence_mismatch",
            })
            events = client.get(self.path + "/activity", headers=headers).json()["events"]
            self.assertEqual([event["kind"] for event in events], ["approved", "rollback_blocked"])
            self.assertEqual(events[-1]["reason_code"], "release_evidence_mismatch")
            self.assertNotIn("reason", events[-1])

        assert_block_projection()
        with self.database.connect(ADMIN) as admin:
            admin.execute("UPDATE enterpriseops_workflow.dispatch_outbox SET result = result - 'reason_code' WHERE task_id = %s",
                          (task_id,))
        assert_block_projection()

    def test_inconsistent_release_reference_blocks_approval_and_allows_rejection(self):
        proposal = self.proposal.model_copy(update={
            "version": 2, "evidence_refs": ("deployment-INC-1042", "deployment-records/contoso-retail/checkout-api@v2.8.1"),
        })
        with self.database.connect(SIMULATOR) as connection:
            fingerprint = publish_rollback(connection, self.scope, self.proposer, proposal)
        headers = self.credentials()
        body = {"version": proposal.version, "fingerprint": fingerprint, "decision": "approved"}
        path = self.path + "/decision"
        denied = self.client.post(path, headers=headers, json=body)
        self.assertEqual(denied.status_code, 412)
        self.assertEqual(denied.headers["cache-control"], "no-store")
        rejected = self.client.post(path, headers=headers, json=body | {"decision": "rejected"})
        self.assertEqual(rejected.status_code, 200, rejected.text)
        self.assertIsNone(rejected.json()["task_id"])

    def test_only_a_proposer_can_publish_one_replacement_for_fresh_approval(self):
        evidence = Path(self.enterContext(TemporaryDirectory())) / "evidence.sqlite3"
        seed(evidence)
        host = str(self.database.socket_dir)
        client = self.enterContext(TestClient(create_app(
            evidence, approval_dsn=make_conninfo(host=host, dbname="postgres", user=APPROVAL_API),
            proposal_dsn=make_conninfo(host=host, dbname="postgres", user=PROPOSAL_API),
        )))
        reference = deployment_record_id(self.scope.tenant_id, self.proposal.service_id, self.proposal.expected_release)
        prior = self.proposal.model_copy(update={"version": 2, "evidence_refs": (*self.proposal.evidence_refs, reference)})
        with self.database.connect(SIMULATOR) as connection:
            fingerprint = publish_rollback(connection, self.scope, self.proposer, prior)
        old = {"version": prior.version, "fingerprint": fingerprint}
        proposer, reviewer = self.credentials(principal=self.proposer), self.credentials()
        path = self.path + "/replacement"
        decision_path = self.path + "/decision"
        self.assertEqual(client.post(path, headers=proposer, json=old).status_code, 409)
        approved = client.post(decision_path, headers=reviewer, json=old | {"decision": "approved"})
        self.assertEqual(approved.status_code, 200, approved.text)
        task_id = UUID(approved.json()["task_id"])
        evidence.unlink()
        blocked = self.process(task_id, evidence)
        self.assertEqual(blocked.result["reason_code"], "release_evidence_unavailable")
        activity_path = self.path + "/activity"
        original_events = client.get(activity_path, headers=reviewer).json()["events"]
        self.assertEqual([event["kind"] for event in original_events], ["approved", "rollback_blocked"])
        self.assertFalse(client.get(self.path, headers=reviewer).json()["can_replace"])
        self.assertTrue(client.get(self.path, headers=proposer).json()["can_replace"])
        self.assertEqual(client.post(path, headers=reviewer, json=old).status_code, 403)
        self.assertEqual(client.post(path, headers=proposer, json=old).status_code, 412)

        seed(evidence)
        with self.database.connect(ADMIN) as admin:
            admin.execute("UPDATE enterpriseops_workflow.simulator_deployments SET revision = 3 WHERE run_id = %s",
                          (self.scope.run_id,))
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: client.post(path, headers=proposer, json=old), range(2)))
        self.assertEqual(sorted(result.status_code for result in results), [201, 409], [result.text for result in results])
        published = next(result.json() for result in results if result.status_code == 201)
        self.assertNotEqual(published["operation_id"], str(prior.operation_id))
        view = client.get(self.path, headers=reviewer).json()
        self.assertEqual(view["proposal"]["expected_revision"], 3)
        self.assertEqual(view["proposal"]["version"], prior.version + 1)
        self.assertEqual(view["fingerprint"], published["fingerprint"])
        self.assertIsNone(view["decision"])
        self.assertIsNone(view["delivery"])
        self.assertEqual(self.target(), ("v2.8.1", 3, 0))
        self.assertEqual(client.get(activity_path, headers=reviewer).json(), {
            "proposal_version": 3, "events": original_events, "older_attempts_omitted": False,
        })
        self.assertEqual(self.process(task_id, evidence), blocked)
        self.assertEqual(client.post(decision_path, headers=reviewer, json=old | {"decision": "approved"}).status_code, 409)
        new = {"version": published["version"], "fingerprint": published["fingerprint"], "decision": "approved"}
        self.assertEqual(client.post(decision_path, headers=proposer, json=new).status_code, 403)
        approved = client.post(decision_path, headers=reviewer, json=new)
        self.assertEqual(approved.status_code, 200, approved.text)
        result = self.process(UUID(approved.json()["task_id"]), evidence)
        self.assertEqual(result.result["outcome"], "verified")
        self.assertEqual(self.target(), ("v2.8.0", 4, 1))

        other = prior.model_copy(update={"action_id": uuid4(), "operation_id": uuid4()})
        with self.database.connect(SIMULATOR) as connection:
            publish_rollback(connection, self.scope, self.proposer, other)
            decide_rollback(connection, self.scope, self.approver, other, "rejected")
        history = client.get(activity_path, headers=reviewer).json()["events"]
        self.assertEqual(history[:2], original_events)
        self.assertEqual([(event["version"], event["kind"]) for event in history], [
            (2, "approved"), (2, "rollback_blocked"), (3, "approved"), (3, "rollback_applied"), (3, "recovery_verified"),
        ])
        self.assertEqual(len({event["id"] for event in history}), len(history))
        foreign = self.credentials(scope=replace(self.scope, tenant_id="contoso-retail"))
        self.assertEqual(client.get(activity_path, headers=foreign).status_code, 404)

    def test_deployment_evidence_respects_run_session_and_current_source(self):
        source = GitHubSource("fixture-owner/demo", "synthetic")
        binding = (self.scope.tenant_id, self.scope.environment, "INC-1042")
        sources = {binding: source}
        request = IncidentDeploymentRead(schema_version=1, kind=INCIDENT_READ, incident_id=binding[2],
                                         repository=source.repository, github_environment=source.environment, page=1)
        path = f"/v1/approval-runs/{self.scope.run_id}/deployment-evidence"
        dsn = make_conninfo(host=str(self.database.socket_dir), dbname="postgres", user=APPROVAL_API)
        headers = self.credentials()
        with TestClient(create_app(Path("unused.sqlite3"), approval_dsn=dsn, github_sources=sources)) as client:
            self.assertIsNone(client.get(path, headers=headers).json())
            with self.database.connect() as intake:
                receipt = accept_task(intake, self.scope, uuid4(), request.model_dump(mode="json"))
            self.assertEqual(client.get(path, headers=headers).json()["outcome"], "queued")
            with self.database.connect(ROLLBACK_WORKER) as worker:
                lease = claim_task(worker, self.scope, receipt.task_id)
                self.assertEqual(client.get(path, headers=headers).json()["outcome"], "processing")
                committed = complete_task(worker, self.scope, lease, {
                    "outcome": "found", "source": "github", "incident_id": request.incident_id, "page": request.page,
                    "deployments": {"repository": source.repository, "environment": source.environment, "next_page": 2,
                                    "records": [{"id": 9007199254740993, "sha": "a" * 40,
                                                 "created_at": "2026-12-05T00:00:00Z", "updated_at": "2026-12-05T00:00:00Z",
                                                 "environment": source.environment, "payload": "unprojected source data"}]},
                })
            read = client.get(path, headers=headers)
            self.assertEqual(read.status_code, 200, read.text)
            self.assertEqual(read.headers["cache-control"], "no-store")
            view = read.json()
            self.assertEqual((view["outcome"], view["repository"], view["next_page"]), ("found", source.repository, 2))
            self.assertEqual(datetime.fromisoformat(view["collected_at"]), committed.completed_at)
            self.assertEqual(view["records"], [{"id": "9007199254740993", "sha": "a" * 40,
                                                "updated_at": "2026-12-05T00:00:00Z"}])
            other_incident = "INC-2031"
            sources[(*binding[:2], other_incident)] = source
            with self.database.connect() as intake:
                accept_task(intake, self.scope, uuid4(), request.model_copy(
                    update={"incident_id": other_incident},
                ).model_dump(mode="json"))
            self.assertEqual(client.get(path, headers=headers).json()["incident_id"], other_incident)
            investigation_path = self.path + "/deployment-evidence"
            self.assertEqual(client.get(investigation_path, headers=headers).json(), view)
            activity_path = self.path + "/activity"
            activity = client.get(activity_path, headers=headers)
            self.assertEqual(activity.status_code, 200, activity.text)
            self.assertEqual(activity.headers["cache-control"], "no-store")
            self.assertEqual([event["kind"] for event in activity.json()["events"]],
                             ["collection_requested", "deployments_collected"])
            self.assertEqual(datetime.fromisoformat(activity.json()["events"][-1]["occurred_at"]), committed.completed_at)
            foreign = self.credentials(scope=RunScope("contoso-retail", self.scope.environment, self.scope.run_id))
            other_run = self.credentials(scope=replace(self.scope, run_id=uuid4()))
            self.assertIsNone(client.get(path, headers=foreign).json())
            self.assertEqual(client.get(investigation_path, headers=foreign).status_code, 404)
            self.assertEqual(client.get(activity_path, headers=foreign).status_code, 404)
            self.assertEqual(client.get(activity_path).status_code, 401)
            for invalid in (other_run, self.credentials(revoked=True), {}):
                self.assertEqual(client.get(path, headers=invalid).status_code, 401)
            sources[binding] = GitHubSource("fixture-owner/replacement", source.environment)
            self.assertIsNone(client.get(investigation_path, headers=headers).json())
            self.assertEqual(client.get(activity_path, headers=headers).json()["events"], [])

    def test_run_review_queues_only_one_collection_and_replays_the_receipt(self):
        binding = (self.scope.tenant_id, self.scope.environment, "INC-1042")
        sources = {binding: GitHubSource("fixture-owner/demo", "synthetic")}
        dsn = make_conninfo(host=str(self.database.socket_dir), dbname="postgres", user=APPROVAL_API)
        headers = self.credentials(principal=uuid4())
        path = self.path + "/deployment-evidence"
        with TestClient(create_app(Path("unused.sqlite3"), approval_dsn=dsn, github_sources=sources)) as client:
            def collect(operation_id):
                return client.post(path, headers=headers, json={"operation_id": operation_id})

            self.assertEqual(client.get(self.path, headers=headers).json()["deployment_incident_id"], "INC-1042")
            operations = [str(uuid4()), str(uuid4())]
            with ThreadPoolExecutor(2) as pool:
                results = list(pool.map(collect, operations))
            self.assertEqual(sorted(result.status_code for result in results), [202, 409])
            winner = next(index for index, result in enumerate(results) if result.status_code == 202)
            first = results[winner].json()
            self.assertEqual(collect(operations[winner]).json(), first)
            task_id = UUID(first["task_id"])
            self.assertEqual(self.database.dispatch_count(task_id), 1)
            self.assertEqual(client.post(path, headers=self.credentials(revoked=True), json={"operation_id": str(uuid4())}).status_code, 401)
            foreign = self.credentials(scope=replace(self.scope, tenant_id="contoso-retail"))
            self.assertEqual(client.post(path, headers=foreign, json={"operation_id": str(uuid4())}).status_code, 404)
            injected = {"operation_id": str(uuid4()), "repository": "foreign/repo"}
            self.assertEqual(client.post(path, headers=headers, json=injected).status_code, 422)
            with self.database.connect(ROLLBACK_WORKER) as worker:
                lease = claim_task(worker, self.scope, task_id)
                self.assertEqual(lease.request["repository"], "fixture-owner/demo")
                self.assertEqual(lease.request["incident_id"], "INC-1042")
                complete_task(worker, self.scope, lease, {"outcome": "source_unavailable", "source": "github"})
            next_request = collect(operations[1 - winner])
            self.assertEqual(next_request.status_code, 202, next_request.text)
            self.assertNotEqual(next_request.json(), first)
            self.assertEqual(collect(operations[winner]).json(), first)

    def test_other_tenant_and_view_only_principal_cannot_decide(self):
        other = self.credentials(scope=RunScope("contoso-retail", self.scope.environment, self.scope.run_id))
        self.assertEqual(self.client.get(self.path, headers=other).status_code, 404)
        self.assertEqual(self.client.post(self.path + "/decision", headers=other, json=self.body).status_code, 404)
        viewer = self.credentials(principal=uuid4())
        review = self.client.get(self.path, headers=viewer)
        self.assertEqual(review.status_code, 200)
        self.assertFalse(review.json()["can_decide"])
        self.assertEqual(self.client.post(self.path + "/decision", headers=viewer, json=self.body).status_code, 403)

    def test_stale_or_forged_decisions_do_not_write(self):
        headers = self.credentials()
        path = self.path + "/decision"
        self.assertEqual(
            self.client.post(path, headers=headers, json=self.body | {"principal_id": str(self.proposer)}).status_code,
            422,
        )
        self.assertEqual(
            self.client.post(path, headers=headers, json=self.body | {"fingerprint": "0" * 64}).status_code, 409,
        )
        with self.database.connect(SIMULATOR) as connection:
            newer = self.proposal.model_copy(update={"version": 2})
            updated = publish_rollback(connection, self.scope, self.proposer, newer)
        self.assertEqual(self.client.post(path, headers=headers, json=self.body).status_code, 409)
        result = self.client.post(
            path, headers=headers, json=self.body | {"version": 2, "fingerprint": updated, "decision": "rejected"},
        )
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["decision"], "rejected")
        self.assertIsNone(result.json()["task_id"])
        with self.database.connect(ADMIN) as connection:
            decisions = connection.execute(
                "SELECT version, decision FROM enterpriseops_workflow.rollback_decisions WHERE run_id = %s",
                (self.scope.run_id,),
            ).fetchall()
        self.assertEqual(decisions, [(2, "rejected")])

    def approve(self):
        response = self.client.post(self.path + "/decision", headers=self.credentials(), json=self.body)
        self.assertEqual(response.status_code, 200, response.text)
        return UUID(response.json()["task_id"])

    def target(self):
        with self.database.connect(ADMIN) as connection:
            return connection.execute(
                """SELECT release, revision,
                          (SELECT count(*) FROM enterpriseops_workflow.rollback_receipts WHERE run_id = %s)
                   FROM enterpriseops_workflow.simulator_deployments WHERE run_id = %s""",
                (self.scope.run_id, self.scope.run_id),
            ).fetchone()

    def expire(self, task_id):
        with self.database.connect(ADMIN) as connection:
            connection.execute(
                """UPDATE enterpriseops_workflow.dispatch_outbox
                      SET lease_expires_at = statement_timestamp() - interval '1 second'
                    WHERE task_id = %s""",
                (task_id,),
            )

    def process(self, task_id, evidence_database=None):
        with self.database.connect(ROLLBACK_WORKER) as worker:
            return process_delivery(
                worker, self.scope, task_id, evidence_database, rollback_executor=self.executor, rollback_verifier=self.verifier,
            )

    def test_approval_rolls_back_when_outbox_write_fails(self):
        headers = self.credentials()
        with self.database.connect(ADMIN) as admin:
            admin.execute("REVOKE INSERT ON enterpriseops_workflow.dispatch_outbox FROM eops_approval_api")
            try:
                response = self.client.post(self.path + "/decision", headers=headers, json=self.body)
                self.assertEqual(response.status_code, 503)
                self.assertIsNone(self.client.get(self.path, headers=headers).json()["decision"])
                accepted, = admin.execute(
                    "SELECT count(*) FROM enterpriseops_workflow.accepted_tasks WHERE run_id = %s",
                    (self.scope.run_id,),
                ).fetchone()
                self.assertEqual(accepted, 0)
            finally:
                admin.execute("GRANT INSERT ON enterpriseops_workflow.dispatch_outbox TO eops_approval_api")

    def test_replaying_a_preexisting_approval_queues_it_once(self):
        with self.database.connect(SIMULATOR) as connection:
            decide_rollback(connection, self.scope, self.approver, self.proposal, "approved")
        proposal = self.client.get(self.path, headers=self.credentials()).json()
        self.assertIsNone(proposal["decision"]["task_id"])
        task_id = self.approve()
        self.assertEqual(self.approve(), task_id)
        self.assertEqual(self.database.dispatch_count(task_id), 1)

    def test_worker_cli_executes_verifies_and_replays_across_restart(self):
        task_id = self.approve()
        dsn = make_conninfo(host=str(self.database.socket_dir), dbname="postgres", user=ROLLBACK_WORKER)
        env = os.environ | {
            "ENTERPRISEOPS_WORKFLOW_DSN": dsn,
            "ENTERPRISEOPS_ROLLBACK_EXECUTOR_ID": str(self.executor),
            "ENTERPRISEOPS_ROLLBACK_VERIFIER_ID": str(self.verifier),
        }
        command = [
            sys.executable, "-m", "enterpriseops_api.workflows.workflow_worker", "--tenant", self.scope.tenant_id,
            "--environment", self.scope.environment, "--run-id", str(self.scope.run_id), "--task-id", str(task_id),
        ]
        first = json.loads(subprocess.check_output(command, env=env, text=True, timeout=10))
        self.assertEqual(first["result"]["outcome"], "verified")
        self.assertEqual(first["result"]["verification"]["observed_release"], "v2.8.0")
        self.database.stop()
        self.database.start()
        replay = json.loads(subprocess.check_output(command, env=env, text=True, timeout=10))
        self.assertEqual(replay, first)
        self.assertEqual(self.target(), ("v2.8.0", 2, 1))
        view = self.client.get(self.path, headers=self.credentials()).json()
        self.assertEqual(view["delivery"], {
            "outcome": "verified",
            "verification": {"observed_release": "v2.8.0", "observed_revision": 2, "healthy": True},
        })

    def test_worker_blocks_a_rollback_revoked_after_enqueue(self):
        task_id = self.approve()
        with self.database.connect(SIMULATOR) as connection:
            revoke_rollback(connection, self.scope, self.approver, self.proposal)
        result = self.process(task_id)
        self.assertEqual(result.result["outcome"], "blocked")
        self.assertEqual(self.target(), ("v2.8.1", 1, 0))
        activity = self.client.get(self.path + "/activity", headers=self.credentials())
        self.assertEqual([event["kind"] for event in activity.json()["events"]],
                         ["approved", "approval_revoked", "rollback_blocked"])
        self.assertNotIn("reason_code", activity.json()["events"][-1])

    def test_worker_records_unhealthy_verification_separately_from_execution(self):
        task_id = self.approve()
        with self.database.connect(ADMIN) as admin:
            admin.execute(
                "UPDATE enterpriseops_workflow.simulator_deployments SET rollback_healthy = false WHERE run_id = %s",
                (self.scope.run_id,),
            )
        result = self.process(task_id)
        self.assertEqual(result.result["outcome"], "verification_failed")
        self.assertEqual(self.target(), ("v2.8.0", 2, 1))

    def test_worker_recovers_an_effect_committed_before_result_was_recorded(self):
        task_id = self.approve()
        path, headers = self.path + "/activity", self.credentials()
        self.assertEqual([event["kind"] for event in self.client.get(path, headers=headers).json()["events"]], ["approved"])
        with self.database.connect(ROLLBACK_WORKER) as worker:
            lease = claim_task(worker, self.scope, task_id)
            receipt, _ = execute_queued_rollback(worker, self.scope, self.executor, lease)
            self.assertIsNone(get_task_result(worker, self.scope, task_id))
        applied = self.client.get(path, headers=headers).json()["events"]
        self.assertEqual([event["kind"] for event in applied], ["approved", "rollback_applied"])
        self.assertEqual(datetime.fromisoformat(applied[-1]["occurred_at"]), receipt.executed_at)
        self.expire(task_id)
        result = self.process(task_id)
        self.assertEqual(result.result["receipt"]["executed_at"], receipt.executed_at.isoformat())
        self.assertEqual(result.result["outcome"], "verified")
        self.assertEqual(self.target(), ("v2.8.0", 2, 1))
        verified = self.client.get(path, headers=headers).json()
        self.assertEqual(verified["proposal_version"], self.proposal.version)
        self.assertEqual(verified["events"][:-1], applied)
        self.assertEqual(verified["events"][-1]["kind"], "recovery_verified")
        self.assertEqual(datetime.fromisoformat(verified["events"][-1]["occurred_at"]), result.completed_at)
        self.process(task_id)
        self.assertEqual(self.client.get(path, headers=headers).json(), verified)

        with self.database.connect(SIMULATOR) as connection:
            newer = self.proposal.model_copy(update={"version": 2, "operation_id": uuid4()})
            publish_rollback(connection, self.scope, self.proposer, newer)
        self.assertEqual(self.client.get(path, headers=headers).json(), verified | {"proposal_version": 2})

    def test_expired_or_forged_lease_cannot_authorize_execution(self):
        task_id = self.approve()
        with self.database.connect(ROLLBACK_WORKER) as worker:
            lease = claim_task(worker, self.scope, task_id)
            with self.assertRaises(LeaseLost):
                execute_queued_rollback(worker, self.scope, self.executor, replace(lease, version=lease.version + 1))
            self.expire(task_id)
            with self.assertRaises(LeaseLost):
                execute_queued_rollback(worker, self.scope, self.executor, lease)
        self.assertEqual(self.target(), ("v2.8.1", 1, 0))

    def test_lease_expiry_during_execution_rolls_back_effect_and_receipt(self):
        task_id = self.approve()
        with self.database.connect(ADMIN) as admin, self.database.connect(ROLLBACK_WORKER) as worker:
            lease = claim_task(worker, self.scope, task_id)
            admin.execute("""
                CREATE FUNCTION enterpriseops_workflow.test_expire_on_receipt()
                RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    UPDATE enterpriseops_workflow.dispatch_outbox AS delivery
                       SET lease_expires_at = statement_timestamp() - interval '1 second'
                      FROM enterpriseops_workflow.accepted_tasks AS task
                     WHERE (task.tenant_id, task.environment, task.run_id, task.operation_id)
                           = (NEW.tenant_id, NEW.environment, NEW.run_id, NEW.operation_id)
                       AND (delivery.tenant_id, delivery.environment, delivery.run_id, delivery.task_id)
                           = (task.tenant_id, task.environment, task.run_id, task.task_id);
                    RETURN NEW;
                END
                $$;
                CREATE TRIGGER test_expire_on_receipt BEFORE INSERT ON enterpriseops_workflow.rollback_receipts
                    FOR EACH ROW EXECUTE FUNCTION enterpriseops_workflow.test_expire_on_receipt();
            """)
            try:
                with self.assertRaises(LeaseLost):
                    execute_queued_rollback(worker, self.scope, self.executor, lease)
                self.assertEqual(self.target(), ("v2.8.1", 1, 0))
                self.assertIsNone(get_task_result(worker, self.scope, task_id))
            finally:
                admin.execute("""
                    DROP TRIGGER test_expire_on_receipt ON enterpriseops_workflow.rollback_receipts;
                    DROP FUNCTION enterpriseops_workflow.test_expire_on_receipt();
                """)
        self.expire(task_id)
        self.assertEqual(self.process(task_id).result["outcome"], "verified")

    def test_api_database_role_cannot_issue_sessions_edit_proposals_or_execute_rollbacks(self):
        with self.database.connect(APPROVAL_API) as connection:
            for query in (
                "SELECT token_digest FROM enterpriseops_workflow.approval_run_sessions",
                "DELETE FROM enterpriseops_workflow.approval_run_sessions",
                "UPDATE enterpriseops_workflow.rollback_proposals SET version = 2",
                "SELECT executor_id FROM enterpriseops_workflow.rollback_receipts",
                "UPDATE enterpriseops_workflow.rollback_receipts SET executed_at = statement_timestamp()",
                "UPDATE enterpriseops_workflow.simulator_deployments SET healthy = true",
            ):
                with self.subTest(query=query), self.assertRaises(InsufficientPrivilege):
                    connection.execute(query)

    def test_approval_routes_are_opt_in(self):
        with TestClient(create_app(Path("unused.sqlite3"))) as evidence_only:
            self.assertEqual(evidence_only.get(self.path, headers=self.credentials()).status_code, 404)

    def test_session_lookup_holds_a_lock_against_concurrent_revocation(self):
        headers = self.credentials()
        digest = sha256(headers["Authorization"].removeprefix("Bearer ").encode()).digest()
        with self.database.connect(APPROVAL_API) as api, self.database.connect(ADMIN) as administrator:
            with api.transaction():
                session = api.execute(
                    "SELECT * FROM enterpriseops_workflow.resolve_approval_session(%s, %s)",
                    (digest, self.scope.run_id),
                ).fetchone()
                self.assertIsNotNone(session)
                with self.assertRaises(LockNotAvailable), administrator.transaction():
                    administrator.execute("SET LOCAL lock_timeout = '100ms'")
                    administrator.execute(
                        """UPDATE enterpriseops_workflow.approval_run_sessions SET revoked_at = statement_timestamp()
                             WHERE token_digest = %s""",
                        (digest,),
                    )
            administrator.execute(
                """UPDATE enterpriseops_workflow.approval_run_sessions SET revoked_at = statement_timestamp()
                     WHERE token_digest = %s""",
                (digest,),
            )
        self.assertEqual(self.client.get(self.path, headers=headers).status_code, 401)
