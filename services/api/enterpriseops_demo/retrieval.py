"""Index the historical synthetic sources explicitly assigned to a local demo run."""
from hashlib import sha256
import json
from pathlib import Path

from enterpriseops_api.embeddings import MODEL_ID
from enterpriseops_api.workflow_intake import scoped_transaction


CORPUS = Path(__file__).resolve().parents[1] / "examples" / "retrieval"
TENANTS = {"northstar-commerce", "contoso-retail"}


def sources(tenant):
    if tenant not in TENANTS:
        raise ValueError("No synthetic search corpus for this tenant.")
    directory = CORPUS / tenant
    for row in json.loads((directory / "incidents.json").read_bytes()):
        ref = f"{tenant}/incidents/{row['id']}"
        body = " ".join(row[k] for k in ("symptom", "cause", "resolution"))
        version = sha256(json.dumps(row, separators=(",", ":"), sort_keys=True).encode()).hexdigest()
        yield ref, "incident", version, row["title"], body
    for path in sorted((directory / "runbooks").glob("*.md")):
        raw = path.read_bytes()
        title, body = raw.decode().split("\n", 1)
        yield f"{tenant}/runbooks/{path.name}", "runbook", sha256(raw).hexdigest(), title.removeprefix("# "), body.strip()


def index_sources(connection, run, encoder=None):
    if run.scope.environment != "demo":
        raise ValueError("Synthetic search sources require a demo run.")
    rows = list(sources(run.scope.tenant_id))
    key = (*run.scope.key, run.action_id)
    vectors = [(ref, version, MODEL_ID, encoder.encode(title + "\n" + body))
               for ref, _, version, title, body in rows] if encoder else []
    with scoped_transaction(connection, run.scope), connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (str(run.action_id),))
        cursor.execute("""DELETE FROM enterpriseops_workflow.investigation_sources
            WHERE (tenant_id,environment,run_id,action_id)=(%s,%s,%s,%s)""", key)
        cursor.executemany("""INSERT INTO enterpriseops_workflow.investigation_sources
            (tenant_id, environment, run_id, action_id, source_ref, source_kind, source_version, title, body)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""", [(*key, *row) for row in rows])
        if vectors:
            cursor.executemany("""INSERT INTO enterpriseops_workflow.investigation_vectors
                (tenant_id,environment,run_id,action_id,source_ref,source_version,model_id,embedding)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s::public.vector)""", [(*key, *row) for row in vectors])
