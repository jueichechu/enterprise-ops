from hashlib import sha256
import os
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
import psycopg

from enterpriseops_api.main import create_app
from enterpriseops_demo.__main__ import provision, temporary_database
from enterpriseops_demo.incident_graph import session_token
from enterpriseops_demo.retrieval import index_sources, sources


@unittest.skipUnless(which("pg_ctl") and which("initdb") and os.geteuid() != 0, "requires local PostgreSQL")
class InvestigationSearchTest(unittest.TestCase):
    def test_scope_refresh_and_revocation(self):
        with TemporaryDirectory(dir="/tmp") as tmp, temporary_database(Path(tmp)) as dsn:
            north, south = provision(dsn)
            token = session_token(north, dsn, north.scope.tenant_id)
            headers = {"Authorization": "Bearer " + token}
            path = f"/v1/approval-runs/{north.scope.run_id}/proposals/{north.action_id}/search"
            with TestClient(create_app(Path(tmp) / "ledger", approval_dsn=dsn("demo_review"))) as client:
                def lookup(text):
                    return client.get(path, params={"q": text}, headers=headers)

                hits = lookup("payment capture").json()
                self.assertTrue(hits)
                self.assertTrue(all(hit["source_ref"].startswith("northstar-commerce/") for hit in hits))
                self.assertEqual(lookup("barcode").json(), [])
                self.assertEqual(lookup("the and or").json(), [])
                self.assertEqual(client.get(path, params={"q": "checkout"}).status_code, 401)
                self.assertEqual(client.get(path.replace(str(north.action_id), str(uuid4())),
                                            params={"q": "checkout"}, headers=headers).status_code, 404)
                self.assertEqual(client.get(path.replace(str(north.scope.run_id), str(south.scope.run_id)),
                                            params={"q": "barcode"}, headers=headers).status_code, 401)
                kept = [row for row in sources(north.scope.tenant_id) if row[0] != hits[0]["source_ref"]]
                with psycopg.connect(dsn("demo_search_writer")) as writer:
                    with patch("enterpriseops_demo.retrieval.sources", return_value=[*kept, kept[0]]):
                        with self.assertRaises(psycopg.errors.UniqueViolation):
                            index_sources(writer, north)
                    self.assertEqual(lookup("payment capture").json(), hits)
                    with patch("enterpriseops_demo.retrieval.sources", return_value=kept):
                        index_sources(writer, north)
                self.assertNotIn(hits[0]["source_ref"], [hit["source_ref"] for hit in lookup("payment capture").json()])
                with psycopg.connect(dsn("demo_admin")) as admin:
                    admin.execute("UPDATE enterpriseops_workflow.approval_run_sessions SET revoked_at=now() WHERE token_digest=%s",
                                  (sha256(token.encode()).digest(),))
                denied = lookup("payment capture")
                self.assertEqual(denied.status_code, 401)
                self.assertEqual(denied.headers["Cache-Control"], "no-store")

    @unittest.skipUnless(os.environ.get("EOPS_TEST_EMBEDDING_DIR"), "requires pinned model files and pgvector")
    def test_vector_scope_version_and_revocation(self):
        from enterpriseops_api.retrieval.embeddings import SentenceEncoder
        encoder = SentenceEncoder(Path(os.environ["EOPS_TEST_EMBEDDING_DIR"]))
        with TemporaryDirectory(dir="/tmp") as tmp, temporary_database(Path(tmp)) as dsn:
            north, south = provision(dsn, encoder=encoder)
            token = session_token(north, dsn, north.scope.tenant_id)
            headers = {"Authorization": "Bearer " + token}
            path = f"/v1/approval-runs/{north.scope.run_id}/proposals/{north.action_id}/search"
            params = {"q": "The shopper was billed twice", "method": "vector"}
            with TestClient(create_app(Path(tmp) / "ledger", approval_dsn=dsn("demo_review"), encoder=encoder)) as client:
                hits = client.get(path, params=params, headers=headers).json()
                self.assertEqual(len(hits), 5)
                self.assertTrue(all(h["source_ref"].startswith("northstar-commerce/") for h in hits))
                self.assertEqual(client.get(path, params=params).status_code, 401)
                self.assertEqual(client.get(path.replace(str(north.scope.run_id), str(south.scope.run_id)),
                                            params=params, headers=headers).status_code, 401)
                self.assertEqual(client.get(path.replace(str(north.action_id), str(uuid4())),
                                            params=params, headers=headers).status_code, 404)
                with psycopg.connect(dsn("demo_admin")) as admin:
                    admin.execute("""UPDATE enterpriseops_workflow.investigation_vectors SET source_version=%s
                                    WHERE run_id=%s AND source_ref=%s""",
                                 ("0" * 64, north.scope.run_id, hits[-1]["source_ref"]))
                self.assertEqual(client.get(path, params=params, headers=headers).status_code, 503)
                kept = [row for row in sources(north.scope.tenant_id) if row[0] != hits[0]["source_ref"]]
                with patch("enterpriseops_demo.retrieval.sources", return_value=kept):
                    with psycopg.connect(dsn("demo_search_writer")) as writer:
                        index_sources(writer, north, encoder)
                refreshed = client.get(path, params=params, headers=headers).json()
                self.assertEqual(len(refreshed), 5)
                self.assertNotIn(hits[0]["source_ref"], [h["source_ref"] for h in refreshed])
                with psycopg.connect(dsn("demo_admin")) as admin:
                    admin.execute("UPDATE enterpriseops_workflow.approval_run_sessions SET revoked_at=now() WHERE token_digest=%s",
                                  (sha256(token.encode()).digest(),))
                self.assertEqual(client.get(path, params=params, headers=headers).status_code, 401)
