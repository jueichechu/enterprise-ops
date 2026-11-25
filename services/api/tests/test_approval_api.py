from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from secrets import token_urlsafe
import unittest
from uuid import uuid4

from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo
from psycopg.errors import InsufficientPrivilege, LockNotAvailable

from enterpriseops_api.main import create_app
from enterpriseops_api.simulator import RollbackProposal, publish_rollback
from enterpriseops_api.workflow_intake import RunScope
from test_workflow_intake import ADMIN, APPROVAL_API, POSTGRES_AVAILABLE, SIMULATOR, temporary_postgres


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
                   VALUES (%s, %s, %s, %s, 'propose'), (%s, %s, %s, %s, 'approve')""",
                (*self.scope.key, self.proposer, *self.scope.key, self.approver),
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

    def test_session_reads_exact_proposal_and_records_replayable_decision(self):
        headers = self.credentials()
        proposal = self.client.get(self.path, headers=headers)
        self.assertEqual(proposal.status_code, 200)
        self.assertEqual(proposal.headers["cache-control"], "no-store")
        self.assertEqual(proposal.json()["fingerprint"], self.fingerprint)
        self.assertEqual(proposal.json()["proposal"]["rollback_release"], "v2.8.0")
        self.assertIsNone(proposal.json()["decision"])
        first = self.client.post(self.path + "/decision", headers=headers, json=self.body)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["decision"], "approved")
        replay = self.client.post(self.path + "/decision", headers=headers, json=self.body)
        self.assertEqual(replay.json(), first.json())
        self.assertEqual(self.client.get(self.path, headers=headers).json()["decision"], first.json())
        with self.database.connect(ADMIN) as connection:
            stored = connection.execute(
                "SELECT approver_id FROM enterpriseops_workflow.rollback_decisions WHERE run_id = %s",
                (self.scope.run_id,),
            ).fetchall()
        self.assertEqual(stored, [(self.approver,)])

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

    def test_other_tenant_and_view_only_principal_cannot_decide(self):
        other = self.credentials(scope=RunScope("contoso-retail", self.scope.environment, self.scope.run_id))
        self.assertEqual(self.client.get(self.path, headers=other).status_code, 404)
        self.assertEqual(self.client.post(self.path + "/decision", headers=other, json=self.body).status_code, 404)
        viewer = self.credentials(principal=uuid4())
        self.assertEqual(self.client.get(self.path, headers=viewer).status_code, 200)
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
        with self.database.connect(ADMIN) as connection:
            decisions = connection.execute(
                "SELECT version, decision FROM enterpriseops_workflow.rollback_decisions WHERE run_id = %s",
                (self.scope.run_id,),
            ).fetchall()
        self.assertEqual(decisions, [(2, "rejected")])

    def test_api_database_role_cannot_issue_sessions_edit_proposals_or_execute_rollbacks(self):
        with self.database.connect(APPROVAL_API) as connection:
            for query in (
                "SELECT token_digest FROM enterpriseops_workflow.approval_run_sessions",
                "DELETE FROM enterpriseops_workflow.approval_run_sessions",
                "UPDATE enterpriseops_workflow.rollback_proposals SET version = 2",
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
