"""Measure macro Recall@5 on the labeled synthetic corpus through the signed-in search API."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
from importlib.metadata import version

import psycopg
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient

from enterpriseops_api.retrieval.embeddings import MODEL_ID, SentenceEncoder
from enterpriseops_api.main import create_app
from enterpriseops_demo.__main__ import provision, temporary_database
from enterpriseops_demo.incident_graph import session_token
from enterpriseops_demo.retrieval import CORPUS, sources
from .benchmark_data import RESULTS


def evaluate(model_dir=None):
    encoder = SentenceEncoder(model_dir) if model_dir else None
    method = "vector" if encoder else "lexical"
    labels_raw = (CORPUS / "queries.json").read_bytes()
    labels = json.loads(labels_raw)
    results = []
    manifest = {}
    with TemporaryDirectory(dir="/tmp") as tmp, temporary_database(Path(tmp)) as dsn:
        runs = provision(dsn, encoder=encoder)
        if encoder:
            with psycopg.connect(dsn("demo_review")) as connection:
                extension, = connection.execute("SELECT extversion FROM pg_extension WHERE extname='vector'").fetchone()
        if set(labels) != {run.scope.tenant_id for run in runs}:
            raise ValueError("Query labels must cover each demo tenant.")
        app = create_app(Path(tmp) / "ledger.sqlite3", approval_dsn=dsn("demo_review"), encoder=encoder)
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
                    reply = client.get(path, params={"q": query, "method": method}, headers={"Authorization": "Bearer " + token})
                    reply.raise_for_status()
                    hits = reply.json()
                    ranked = [hit["source_ref"] for hit in hits]
                    if len(ranked) > 5 or len(set(ranked)) != len(ranked) or any(
                        allowed.get(hit["source_ref"]) != hit["source_version"] for hit in hits
                    ):
                        raise ValueError("Invalid source scope, version or ranking.")
                    results.append({"tenant": tenant, "query": query, "relevant": sorted(expected), "retrieved": ranked,
                                    "recall_at_5": len(expected.intersection(ranked)) / len(expected)})
    report = {"method": "pgvector-exact-cosine-v1" if encoder else "postgres-english-lexical-v1", "source": "synthetic", "labels_sha256": sha256(labels_raw).hexdigest(),
            "corpus_sha256": sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest(),
            "source_counts": {tenant: len(refs) for tenant, refs in manifest.items()},
            "query_count": len(results), "macro_recall_at_5": sum(r["recall_at_5"] for r in results) / len(results),
            "queries": results}

    if encoder:
        baseline = json.loads((RESULTS / "lexical-baseline.json").read_bytes())
        if any(report[k] != baseline[k] for k in ("labels_sha256", "corpus_sha256", "query_count")):
            raise ValueError("The labels or corpus differ from the frozen lexical baseline.")
        for current, prior in zip(results, baseline["queries"], strict=True):
            if any(current[k] != prior[k] for k in ("tenant", "query", "relevant")):
                raise ValueError("Baseline query mismatch.")
            current["lexical_recall_at_5"] = prior["recall_at_5"]
            current["delta"] = current["recall_at_5"] - prior["recall_at_5"]
        report.update(model_id=MODEL_ID, pgvector_version=extension,
                      runtime={p: version(p) for p in ("onnxruntime", "tokenizers", "numpy")},
                      lexical_macro_recall_at_5=baseline["macro_recall_at_5"],
                      delta=report["macro_recall_at_5"] - baseline["macro_recall_at_5"])
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--embedding-dir", type=Path, help="Compare pinned local embeddings against the frozen lexical baseline")
    print(json.dumps(evaluate(parser.parse_args().embedding_dir), indent=2))
