"""Synthetic incident and retrieval labels for the fixed synthetic evaluation."""
import csv
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from contextlib import closing

from enterpriseops_api.simulation.deployments import deployment_record_id
from enterpriseops_api.integrations.gcs_runbooks import RunbookSource
from enterpriseops_api.incidents.runbook_policy import RunbookPolicy
from enterpriseops_demo.runbooks import runbook_evidence

ROOT = Path(__file__).resolve().parents[2]
DATASETS = ROOT / "datasets"
RESULTS = ROOT / "results"
TENANTS = {"northstar": "northstar-commerce", "contoso": "contoso-retail"}
OUTCOMES = {
    "change_a": ("approved", "resolved", "simulator_recovery_verified", "verified", 2, True),
    "change_b": ("rejected", "stopped", "decision_rejected_or_revoked", None, 1, False),
    "change_c": ("unhealthy_target", "escalated", "verification_failed", "verification_failed", 2, False),
}


@lru_cache
def dataset():
    cases, queries, documents = [], [], {}
    for name, tenant in TENANTS.items():
        documents[tenant] = []
        with (DATASETS / f"{name}.csv").open(encoding="utf-8", newline="") as file:
            for row in csv.DictReader(file):
                service = row["service"]
                refs = []
                for kind in ("incident", "runbook"):
                    ref = f"{tenant}/{kind}/{service}"
                    body = row[kind]
                    refs.append(ref)
                    documents[tenant].append((ref, kind, sha256(body.encode()).hexdigest(), service, body))
                for field, relevant in (("history_query", refs[:1]), ("procedure_query", refs[1:]),
                                        ("joint_query", refs), ("history_paraphrase", refs[:1]),
                                        ("procedure_paraphrase", refs[1:])):
                    queries.append({"tenant": tenant, "topic": service, "query": row[field], "relevant": relevant})
                for field, (kind, status, reason, outcome, revision, healthy) in OUTCOMES.items():
                    index = len(cases) + 1
                    cases.append(dict(tenant=tenant, incident=f"INC-{7000+index}", service=service,
                                      change=row[field], current=f"v5.{index}.1", previous=f"v5.{index}.0",
                                      case=kind, status=status, reason=reason, worker_outcome=outcome,
                                      revision=revision, healthy=healthy, required_source=refs[0]))
    if (len(queries) != 200 or len({q["query"] for q in queries}) != 200 or len(cases) != 120
            or len({c["change"] for c in cases}) != 120 or len({d[0] for rows in documents.values() for d in rows}) != 80):
        raise ValueError("Invalid benchmark counts or duplicate inputs.")
    return cases, queries, documents


def signature():
    return sha256(json.dumps(dataset(), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def verify():
    if signature() != (DATASETS / "v1.sha256").read_text().strip():
        raise ValueError("Frozen benchmark inputs have changed.")


@lru_cache
def policy():
    cases, _, docs = dataset()
    bindings = {(c["tenant"], "demo", c["incident"]): RunbookSource("demo-"+c["tenant"], c["service"]+".md")
                for c in cases}
    books = {("demo-"+tenant, title+".md"): body for tenant, rows in docs.items()
             for _, kind, _, title, body in rows if kind == "runbook"}
    return RunbookPolicy(bindings, lambda source: runbook_evidence(source, books[source.bucket, source.object_name]))


def create_app():
    from enterpriseops_api.main import environment_app
    verify()
    books = policy()
    return environment_app(books.sources, books.reader, "synthetic")


def seed_cases(ledger):
    with closing(sqlite3.connect(ledger)) as db, db:
        for case in dataset()[0]:
            tenant, incident = case["tenant"], case["incident"]
            ref = deployment_record_id(tenant, case["service"], case["current"])
            payload = dict(id=incident+"-release", customerId=tenant, incidentId=incident, title=case["service"],
                           source="Release ledger", sourceRecordId=ref, observedAt="2026-12-12T12:00:00Z",
                           summary=case["change"], notice="Synthetic benchmark release",
                           detail=dict(kind="deployment", change=case["change"], previousRelease=case["previous"],
                                       deployedRelease=case["current"]))
            db.execute("INSERT INTO deployments VALUES (?,?,?)", (tenant, incident, json.dumps(payload)))
