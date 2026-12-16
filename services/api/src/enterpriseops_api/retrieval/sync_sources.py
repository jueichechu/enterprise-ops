"""Refresh one assigned investigation from a dedicated BigQuery table and explicit GCS objects."""
import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
from urllib.parse import quote
from uuid import UUID, uuid4

import google.auth
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
import psycopg
from pydantic import BaseModel, ConfigDict, Field
from requests import RequestException

from enterpriseops_api.integrations.bigquery_readiness import TableRef, bounded_body
from enterpriseops_api.retrieval.embeddings import SentenceEncoder
from enterpriseops_api.integrations.gcs_runbooks import READ_SCOPE, RunbookSource, RunbookMissing, RunbookReadError, read_runbook
from enterpriseops_api.incidents.runbook_policy import runbook_reference
from enterpriseops_api.retrieval.source_index import replace_sources
from enterpriseops_api.workflows.workflow_intake import RunScope, scoped_transaction


class Binding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: str = Field(pattern=r"^[a-z0-9-]{1,64}$")
    environment: str = Field(pattern=r"^[a-z0-9-]{1,64}$")
    run_id: UUID
    action_id: UUID
    table: TableRef
    runbooks: list[RunbookSource] = Field(max_length=16)


class Incident(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    tenant_id: str
    environment: str
    id: str = Field(pattern=r"^INC-[0-9]{1,12}$")
    title: str = Field(min_length=1, max_length=200)
    symptom: str = Field(min_length=1, max_length=1024)
    cause: str = Field(min_length=1, max_length=1024)
    resolution: str = Field(min_length=1, max_length=1024)


def table_snapshot(client, binding):
    table = binding.table
    url = f"https://bigquery.googleapis.com/bigquery/v2/projects/{table.projectId}/datasets/{table.datasetId}/tables/{table.tableId}"

    def get(path, params):
        with client.get(path, params=params, allow_redirects=False, timeout=(3, 8), stream=True) as response:
            if response.status_code != 200:
                raise ValueError("BigQuery source unavailable.")
            payload = json.loads(bounded_body(response))
            if not isinstance(payload, dict):
                raise ValueError("Invalid BigQuery response.")
            return payload

    def metadata():
        return get(url, {"fields": "tableReference,type,etag,lastModifiedTime,numRows,schema(fields(name,type,mode))"})

    before = metadata()
    if (before["tableReference"] != table.model_dump() or before["type"] != "TABLE" or not before["etag"]
            or not 0 <= int(before["numRows"]) <= 200):
        raise ValueError("Invalid incident snapshot.")
    fields = before["schema"]["fields"]
    names = [field["name"] for field in fields]
    if (sorted(names) != sorted(Incident.model_fields) or
            any(f["type"] != "STRING" or f.get("mode", "NULLABLE") not in {"REQUIRED", "NULLABLE"} for f in fields)):
        raise ValueError("Unexpected incident schema.")
    updated = datetime.fromtimestamp(int(before["lastModifiedTime"]) / 1000, timezone.utc)
    rows = {}
    params = {"maxResults": 50}
    for _ in range(8):
        page = get(url + "/data", params)
        if int(page["totalRows"]) != int(before["numRows"]):
            raise ValueError("Incident row count changed.")
        for value in page.get("rows", []):
            item = Incident.model_validate(dict(zip(names, [cell["v"] for cell in value["f"]], strict=True)))
            if ((item.tenant_id, item.environment) != (binding.tenant_id, binding.environment)
                    or item.id in rows or len(rows) >= 200):
                raise ValueError("Duplicate, oversized or foreign incident snapshot.")
            rows[item.id] = item
        if not page.get("pageToken"):
            break
        if not isinstance(page["pageToken"], str) or len(page["pageToken"]) > 4096:
            raise ValueError("Invalid page cursor.")
        params = {"maxResults": 50, "pageToken": page["pageToken"]}
    else:
        raise ValueError("Incident pagination limit reached.")
    if len(rows) != int(before["numRows"]) or metadata() != before:
        raise ValueError("Incident snapshot changed or is incomplete.")
    return rows.values(), updated


def refresh(connection, binding, client, encoder=None):
    scope = RunScope(binding.tenant_id, binding.environment, binding.run_id)
    key = (*scope.key, binding.action_id)
    refresh_id = uuid4()
    # Invalidate before remote reads. A failed or slower refresh cannot expose withdrawn content.
    with scoped_transaction(connection, scope):
        connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (str(binding.action_id),))
        connection.execute("""INSERT INTO enterpriseops_workflow.source_refreshes
            (tenant_id,environment,run_id,action_id,refresh_id) VALUES (%s,%s,%s,%s,%s)
            ON CONFLICT (tenant_id,environment,run_id,action_id) DO UPDATE
            SET refresh_id=excluded.refresh_id, started_at=clock_timestamp(), completed_at=NULL""", (*key, refresh_id))
        connection.execute("""DELETE FROM enterpriseops_workflow.investigation_sources
            WHERE (tenant_id,environment,run_id,action_id)=(%s,%s,%s,%s)""", key)

    rows, provenance = [], {}
    incidents, updated = table_snapshot(client, binding)
    table = binding.table
    for item in incidents:
        ref = f"bq://{table.projectId}/{table.datasetId}/{table.tableId}/{item.id}"
        version = sha256(item.model_dump_json().encode()).hexdigest()
        rows.append((ref, "incident", version, item.title, " ".join((item.symptom, item.cause, item.resolution))))
        provenance[ref] = ("bigquery", updated)
    missing = 0
    for source in binding.runbooks:
        try:
            book = read_runbook(client, source)
        except RunbookMissing:
            missing += 1
            continue
        title = book.text.split("\n", 1)[0].lstrip("# ").strip()[:160] or source.object_name
        version = runbook_reference(book).split("/")[1]
        base = f"gs://{source.bucket}/{quote(source.object_name, safe='/')}"
        if len(base) > 990 or not book.text.strip():
            raise ValueError("Invalid runbook for search.")
        for offset in range(0, len(book.text), 640):
            ref = f"{base}#char={offset}"
            rows.append((ref, "runbook", version, title, book.text[offset:offset + 720]))
            provenance[ref] = ("gcs", book.version.updated)
            if len(rows) > 512:
                raise ValueError("Snapshot exceeds the chunk limit.")
    replace_sources(connection, scope, binding.action_id, rows, encoder, provenance=provenance, refresh_id=refresh_id)
    return {"incidents": len(incidents), "runbook_chunks": len(rows) - len(incidents), "missing_objects": missing}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binding", type=Path, help="Trusted operator configuration for one run and action")
    parser.add_argument("--embedding-dir", type=Path)
    args = parser.parse_args()
    try:
        binding = Binding.model_validate_json(args.binding.read_bytes())
        encoder = SentenceEncoder(args.embedding_dir) if args.embedding_dir else None
        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/bigquery.readonly", READ_SCOPE])
        with AuthorizedSession(creds, max_refresh_attempts=0, refresh_timeout=5) as client, psycopg.connect(
            os.environ["ENTERPRISEOPS_SEARCH_WRITER_DSN"], connect_timeout=5
        ) as connection:
            client.trust_env = False
            print(json.dumps(refresh(connection, binding, client, encoder)))
    except (ValueError, KeyError, TypeError, OverflowError, GoogleAuthError, RequestException, RunbookReadError, psycopg.Error, OSError):
        parser.exit(2, "Source refresh failed. Check the assigned scope, schema, limits and source permissions.\n")


if __name__ == "__main__":
    main()
