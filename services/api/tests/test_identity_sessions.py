from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from socket import create_connection
from threading import Thread
import unittest
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
import jwt
from jwt.algorithms import RSAAlgorithm
from psycopg.conninfo import make_conninfo
from psycopg.errors import InsufficientPrivilege

from enterpriseops_api.identity_sessions import IdentityConfig
from enterpriseops_api.main import create_app
from enterpriseops_api.simulator import RollbackProposal, publish_rollback
from enterpriseops_api.workflow_intake import RunScope
from test_workflow_intake import ADMIN, APPROVAL_API, POSTGRES_AVAILABLE, SESSION_ISSUER, SIMULATOR, temporary_postgres


ISSUER = "https://issuer.example"
AUDIENCE = "enterpriseops-review"
SUBJECT = "reviewer-subject"


@contextmanager
def fixture_key_set(key):
    public_key = RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    public_key.update(alg="RS256", use="sig", kid="review-key")
    body = json.dumps({"keys": [public_key]}).encode()

    class KeyHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/keys":
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), KeyHandler) as server:
        host, port = server.server_address
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://{host}:{port}/keys"
        finally:
            server.shutdown()
            thread.join(timeout=5)
    try:
        with create_connection((host, port), timeout=1):
            raise RuntimeError("The temporary signing-key listener is still open.")
    except ConnectionRefusedError:
        pass


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


@unittest.skipUnless(POSTGRES_AVAILABLE, "Requires local PostgreSQL tools and a non-root Unix account")
class IdentitySessionsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        jwks_url = cls.enterClassContext(fixture_key_set(cls.key))
        cls.database = cls.enterClassContext(temporary_postgres(simulator=True))
        host = str(cls.database.socket_dir)
        cls.approval_dsn = make_conninfo(host=host, dbname="postgres", user=APPROVAL_API)
        session_dsn = make_conninfo(host=host, dbname="postgres", user=SESSION_ISSUER)
        cls.config = IdentityConfig(ISSUER, AUDIENCE, jwks_url, session_dsn)
        cls.client = cls.enterClassContext(TestClient(
            create_app(Path("unused.sqlite3"), approval_dsn=cls.approval_dsn, identity=cls.config),
        ))

    def setUp(self):
        self.scope = RunScope("northstar-commerce", "demo", uuid4())
        self.reviewer = uuid4()
        proposer = uuid4()
        proposal = RollbackProposal(
            action_id=uuid4(), version=1, operation_id=uuid4(), service_id="checkout-api",
            expected_revision=1, expected_release="v2.8.1", rollback_release="v2.8.0",
            evidence_refs=("deployment-INC-1042",),
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        with self.database.connect(ADMIN) as connection:
            connection.execute(
                """INSERT INTO enterpriseops_workflow.identity_run_memberships
                           (issuer, subject, tenant_id, environment, run_id, principal_id)
                   VALUES (%s, %s, %s, %s, %s, %s)""",
                (ISSUER, SUBJECT, *self.scope.key, self.reviewer),
            )
            connection.execute(
                """INSERT INTO enterpriseops_workflow.simulator_permissions
                           (tenant_id, environment, run_id, principal_id, permission)
                   VALUES (%s, %s, %s, %s, 'propose'), (%s, %s, %s, %s, 'approve')""",
                (*self.scope.key, proposer, *self.scope.key, self.reviewer),
            )
        with self.database.connect(SIMULATOR) as connection:
            self.fingerprint = publish_rollback(connection, self.scope, proposer, proposal)
        self.issue_path = f"/v1/approval-runs/{self.scope.run_id}/sessions"
        self.proposal_path = f"/v1/approval-runs/{self.scope.run_id}/proposals/{proposal.action_id}"
        self.now = int(datetime.now(timezone.utc).timestamp())

    def identity_token(self, *, key=None, kid="review-key", **overrides):
        claims = {
            "iss": ISSUER, "aud": AUDIENCE, "sub": SUBJECT,
            "email": "reviewer@example.com", "iat": self.now - 1, "exp": self.now + 300,
        }
        claims.update(overrides)
        return jwt.encode(claims, key or self.key, algorithm="RS256", headers={"kid": kid})

    def test_verified_member_receives_digest_backed_session_and_can_decide(self):
        issued = self.client.post(
            self.issue_path, headers=bearer(self.identity_token(aud=[AUDIENCE], azp=AUDIENCE)),
            json={"tenant_id": "other-tenant", "principal_id": str(uuid4())},
        )
        self.assertEqual(issued.status_code, 201)
        self.assertEqual(issued.headers["cache-control"], "no-store")
        token = issued.json()["token"]
        expires = datetime.fromisoformat(issued.json()["expires_at"])
        self.assertEqual(expires, datetime.fromtimestamp(self.now + 300, timezone.utc))
        with self.database.connect(ADMIN) as connection:
            stored = connection.execute(
                """SELECT token_digest, tenant_id, environment, run_id, principal_id, expires_at
                     FROM enterpriseops_workflow.approval_run_sessions WHERE run_id = %s""",
                (self.scope.run_id,),
            ).fetchall()
        self.assertEqual(stored, [(sha256(token.encode()).digest(), *self.scope.key, self.reviewer, expires)])
        proposal = self.client.get(self.proposal_path, headers=bearer(token))
        self.assertEqual(proposal.status_code, 200)
        self.assertTrue(proposal.json()["can_decide"])
        decision = self.client.post(
            self.proposal_path + "/decision", headers=bearer(token),
            json={"version": 1, "fingerprint": self.fingerprint, "decision": "approved"},
        )
        self.assertEqual(decision.status_code, 200)
        with self.database.connect(ADMIN) as connection:
            self.assertEqual(connection.execute(
                "SELECT approver_id FROM enterpriseops_workflow.rollback_decisions WHERE run_id = %s",
                (self.scope.run_id,),
            ).fetchall(), [(self.reviewer,)])

    def test_session_lifetime_is_capped_at_fifteen_minutes(self):
        started = datetime.now(timezone.utc)
        issued = self.client.post(self.issue_path, headers=bearer(self.identity_token(exp=self.now + 3600)))
        finished = datetime.now(timezone.utc)
        self.assertEqual(issued.status_code, 201)
        expires = datetime.fromisoformat(issued.json()["expires_at"])
        self.assertLessEqual(started + timedelta(minutes=15), expires)
        self.assertLessEqual(expires, finished + timedelta(minutes=15))

    def test_runs_and_subjects_require_distinct_membership(self):
        other_run = f"/v1/approval-runs/{uuid4()}/sessions"
        for path, token in (
            (other_run, self.identity_token()),
            (self.issue_path, self.identity_token(sub="same-email-different-subject")),
        ):
            with self.subTest(path=path):
                self.assertEqual(self.client.post(path, headers=bearer(token)).status_code, 403)

    def test_missing_invalid_or_mismatched_tokens_are_denied(self):
        cases = {
            "missing bearer": {},
            "unsigned input": bearer("arbitrary"),
            "wrong signature": bearer(self.identity_token(key=self.other_key)),
            "unknown signing key": bearer(self.identity_token(kid="unknown")),
            "wrong issuer": bearer(self.identity_token(iss="https://other.example")),
            "wrong audience": bearer(self.identity_token(aud="other-client")),
            "additional audience": bearer(self.identity_token(aud=[AUDIENCE, "other-client"])),
            "other authorized party": bearer(self.identity_token(azp="other-client")),
            "missing subject": bearer(self.identity_token(sub=None)),
            "expired": bearer(self.identity_token(exp=self.now - 1)),
            "future issue time": bearer(self.identity_token(iat=self.now + 120)),
            "coerced timestamp": bearer(self.identity_token(exp=str(self.now + 300))),
        }
        for case, headers in cases.items():
            with self.subTest(case=case):
                result = self.client.post(self.issue_path, headers=headers)
                self.assertEqual(result.status_code, 401)
                self.assertEqual(result.headers["cache-control"], "no-store")
        with self.database.connect(ADMIN) as connection:
            count, = connection.execute(
                "SELECT count(*) FROM enterpriseops_workflow.approval_run_sessions WHERE run_id = %s",
                (self.scope.run_id,),
            ).fetchone()
        self.assertEqual(count, 0)

    def test_membership_deletion_invalidates_issued_sessions(self):
        identity = bearer(self.identity_token())
        issued = self.client.post(self.issue_path, headers=identity)
        self.assertEqual(issued.status_code, 201)
        review = bearer(issued.json()["token"])
        self.assertEqual(self.client.get(self.proposal_path, headers=review).status_code, 200)
        with self.database.connect(ADMIN) as connection:
            connection.execute(
                "DELETE FROM enterpriseops_workflow.identity_run_memberships WHERE run_id = %s",
                (self.scope.run_id,),
            )
        self.assertEqual(self.client.get(self.proposal_path, headers=review).status_code, 401)
        self.assertEqual(self.client.post(self.issue_path, headers=identity).status_code, 403)

    def test_database_roles_keep_membership_administration_and_issuance_separate(self):
        with self.database.connect(SESSION_ISSUER) as connection:
            for query in (
                "SELECT * FROM enterpriseops_workflow.approval_run_sessions",
                "DELETE FROM enterpriseops_workflow.identity_run_memberships",
                "TRUNCATE enterpriseops_workflow.approval_run_sessions",
            ):
                with self.assertRaises(InsufficientPrivilege):
                    connection.execute(query)
        with self.database.connect(APPROVAL_API) as connection, self.assertRaises(InsufficientPrivilege):
            connection.execute(
                "SELECT enterpriseops_workflow.issue_identity_review_session(%s, %s, %s, %s, %s)",
                (ISSUER, SUBJECT, self.scope.run_id, bytes(32), datetime.now(timezone.utc) + timedelta(minutes=1)),
            )

    def test_signing_key_outage_fails_closed_and_route_is_opt_in(self):
        config = replace(self.config, jwks_url=self.config.jwks_url + "/missing")
        with TestClient(create_app(Path("unused.sqlite3"), identity=config)) as client:
            unavailable = client.post(self.issue_path, headers=bearer(self.identity_token()))
            self.assertEqual(unavailable.status_code, 503)
            self.assertEqual(unavailable.headers["cache-control"], "no-store")
        with TestClient(create_app(Path("unused.sqlite3"), approval_dsn=self.approval_dsn)) as client:
            self.assertEqual(client.post(self.issue_path, headers=bearer(self.identity_token())).status_code, 404)
