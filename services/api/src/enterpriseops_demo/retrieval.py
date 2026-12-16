"""Index the historical synthetic sources explicitly assigned to a local demo run."""
from hashlib import sha256
import json
from pathlib import Path

from enterpriseops_api.retrieval.source_index import replace_sources


CORPUS = Path(__file__).resolve().parents[2] / "examples" / "retrieval"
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
    replace_sources(connection, run.scope, run.action_id, rows, encoder)
