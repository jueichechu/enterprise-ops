from base64 import b64encode
import json
import os
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import google_crc32c
import psycopg
from requests import Response, Session

from enterpriseops_api.retrieval.embeddings import SentenceEncoder
from enterpriseops_api.main import create_app
from enterpriseops_api.retrieval.sync_sources import Binding, Incident, refresh
from enterpriseops_demo.__main__ import provision, temporary_database
from enterpriseops_demo.incident_graph import session_token


def response(value, status=200):
    result = Response()
    result.status_code = status
    result._content = value if isinstance(value, bytes) else json.dumps(value).encode()
    result._content_consumed = True
    return result


@unittest.skipUnless(which("initdb") and which("pg_ctl") and os.geteuid() != 0, "requires disposable PostgreSQL")
class SourceRefreshTest(unittest.TestCase):
    def test_paginated_refresh_and_revocation(self):
        model = os.environ.get("EOPS_TEST_EMBEDDING_DIR")
        encoder = SentenceEncoder(Path(model)) if model else None
        with TemporaryDirectory(dir="/tmp") as tmp, temporary_database(Path(tmp)) as dsn:
            north, south = provision(dsn, encoder=encoder)
            binding = Binding(tenant_id=north.scope.tenant_id, environment="demo", run_id=north.scope.run_id,
                              action_id=north.action_id, table={"projectId":"example-ops-dev", "datasetId":"north", "tableId":"events"},
                              runbooks=[{"bucket":"fixture-north", "object_name":"checkout.md"}])
            headers = {"Authorization": "Bearer " + session_token(north, dsn, north.scope.tenant_id)}
            path = f"/v1/approval-runs/{north.scope.run_id}/proposals/{north.action_id}/search"
            api = self.enterContext(TestClient(create_app(Path(tmp)/"ledger", approval_dsn=dsn("demo_review"), encoder=encoder)))
            client = self.enterContext(Session())
            get = self.enterContext(patch.object(client, "get"))
            table = {"tableReference":binding.table.model_dump(), "etag":"v1", "lastModifiedTime":"1760000000000",
                     "numRows":"2", "type":"TABLE", "schema":{"fields":[{"name":k,"type":"STRING"} for k in Incident.model_fields]}}
            def page(num, tenant=north.scope.tenant_id):
                values = [tenant, "demo", f"INC-{num}", "Outbox backlog", "Delayed notifications", "Paused queue", "Resume delivery"]
                return response({"totalRows":"2","rows":[{"f":[{"v":v} for v in values]}],
                                 **({"pageToken":"second"} if num == 1 else {})})
            text = b"# Backlog repair\nInspect the outbox subscriber."
            book = {"bucket":"fixture-north","name":"checkout.md","generation":"1","metageneration":"1",
                    "updated":"2026-12-10T00:00:00Z","size":str(len(text)),"contentType":"text/markdown",
                    "crc32c":b64encode(google_crc32c.value(text).to_bytes(4,"big")).decode()}
            def lookup(method="lexical"):
                return api.get(path, params={"q":"backlog","method":method},headers=headers)
            with psycopg.connect(dsn("demo_search_writer")) as writer:
                get.side_effect = [response(table),page(1),page(2),response(table),response(book),response(text)]
                self.assertEqual(refresh(writer,binding,client,encoder)["incidents"],2)
                self.assertEqual(get.call_args_list[2].kwargs["params"]["pageToken"],"second")
                answer = api.get(path+"/answer", params={"q":"backlog"}, headers=headers).json()
                self.assertEqual(answer["incident"]["origin"], "bigquery")
                self.assertEqual(answer["runbook"]["origin"], "gcs")
                self.assertEqual(answer["method"], "hybrid" if encoder else "lexical")
                empty_answer = api.get(path+"/answer", params={"q":"unrelated"}, headers=headers).json()
                self.assertIsNone(empty_answer["incident"])
                self.assertIsNone(empty_answer["runbook"])
                hits = lookup().json()
                self.assertEqual({r["origin"] for r in hits},{"bigquery","gcs"})
                if encoder:
                    self.assertEqual({r["source_ref"] for r in lookup("vector").json()},{r["source_ref"] for r in hits})
                citations = [{k:r[k] for k in ("source_ref","source_version")} for r in hits]
                get.side_effect = [response(table),page(1),page(2),response(table),response(book | {"generation":"2"}),response(text)]
                refresh(writer,binding,client,encoder)
                visible = api.post(path+"/citations",headers=headers,json=citations).json()
                self.assertEqual(len(visible),2)
                self.assertTrue(all(c["source_ref"].startswith("bq://") for c in visible))
                empty = table | {"numRows":"0","etag":"v2"}
                get.side_effect = [response(empty),response({"totalRows":"0"}),response(empty),response(b"",404)]
                self.assertEqual(refresh(writer,binding,client,encoder)["missing_objects"],1)
                self.assertEqual(lookup().json(),[])
                if encoder:
                    self.assertEqual(lookup("vector").json(),[])
                get.side_effect = [response(table),page(1),page(2,south.scope.tenant_id)]
                with self.assertRaises(ValueError):
                    refresh(writer,binding,client,encoder)
                self.assertEqual(lookup().status_code,503)
                self.assertEqual(api.get(path+"/answer", params={"q":"backlog"}, headers=headers).status_code, 503)
                self.assertEqual(api.post(path+"/citations",headers=headers,json=citations).json(),[])

                # A slow earlier snapshot must not overwrite a newer refresh.
                def overlap(*args, **kwargs):
                    get.side_effect = [response(empty),response({"totalRows":"0"}),response(empty),response(b"",404)]
                    with psycopg.connect(dsn("demo_search_writer")) as newer:
                        refresh(newer, binding, client, encoder)
                    get.side_effect = [page(1),page(2),response(table),response(book),response(text)]
                    return response(table)
                get.side_effect = overlap
                with self.assertRaisesRegex(ValueError, "superseded"):
                    refresh(writer, binding, client, encoder)
                self.assertEqual(lookup().json(), [])
