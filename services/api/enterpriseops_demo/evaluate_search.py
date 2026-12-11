"""Measure macro Recall@5 on the labeled synthetic corpus through the signed-in search API."""
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient

from enterpriseops_api.main import create_app
from .__main__ import provision, temporary_database
from .incident_graph import session_token
from .retrieval import CORPUS, sources


def evaluate():
    labels_raw = (CORPUS / "queries.json").read_bytes()
    labels = json.loads(labels_raw)
    results = []
    manifest = {}
    with TemporaryDirectory(dir="/tmp") as tmp, temporary_database(Path(tmp)) as dsn:
        runs = provision(dsn)
        if set(labels) != {run.scope.tenant_id for run in runs}:
            raise ValueError("Query labels must cover each demo tenant.")
        app = create_app(Path(tmp) / "ledger.sqlite3", approval_dsn=dsn("demo_review"))
        with TestClient(app) as client:
            for run in runs:
                tenant = run.scope.tenant_id
                allowed = {ref: version for ref, _, version, _, _ in sources(tenant)}
                manifest[tenant] = allowed
                token = session_token(run, dsn, tenant)
                path = f"/v1/approval-runs/{run.scope.run_id}/proposals/{run.action_id}/search"
                for query, relevant in labels[tenant]:
                    expected = {f"{tenant}/{ref}" for ref in relevant}
                    if not expected or not expected <= allowed.keys():
                        raise ValueError("Invalid relevance label.")
                    reply = client.get(path, params={"q": query}, headers={"Authorization": "Bearer " + token})
                    reply.raise_for_status()
                    hits = reply.json()
                    ranked = [hit["source_ref"] for hit in hits]
                    if len(ranked) > 5 or len(set(ranked)) != len(ranked) or any(
                        allowed.get(hit["source_ref"]) != hit["source_version"] for hit in hits
                    ):
                        raise ValueError("Invalid source scope, version or ranking.")
                    results.append({"tenant": tenant, "query": query, "relevant": sorted(expected), "retrieved": ranked,
                                    "recall_at_5": len(expected.intersection(ranked)) / len(expected)})
    return {"method": "postgres-english-lexical-v1", "source": "synthetic", "labels_sha256": sha256(labels_raw).hexdigest(),
            "corpus_sha256": sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest(),
            "source_counts": {tenant: len(refs) for tenant, refs in manifest.items()},
            "query_count": len(results), "macro_recall_at_5": sum(r["recall_at_5"] for r in results) / len(results),
            "queries": results}


if __name__ == "__main__":
    print(json.dumps(evaluate(), indent=2))
