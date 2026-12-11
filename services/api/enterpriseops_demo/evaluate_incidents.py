"""Score delegated incident runs against labeled outcomes and actual simulator effects."""
import argparse
from contextlib import ExitStack
from hashlib import sha256
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
from uuid import uuid4

import psycopg
import requests

from enterpriseops_api.embeddings import MODEL_ID, SentenceEncoder
from enterpriseops_api.seed import seed
from enterpriseops_api.simulator import publish_rollback
from .__main__ import API, SCENARIOS, free_port, provision, provision_scenario, run_pending_rollbacks, serve, temporary_database
from .incident_graph import initialize, observer_session, session_token, specialist_service, supervisor_service
from .retrieval import index_sources, sources


def score_case(label, dsn, origin, supervisor, ledger, encoder):
    tenant = label["tenant"]
    scenario = next(s for s in SCENARIOS if s.tenant == tenant)
    with psycopg.connect(dsn("demo_admin")) as admin:
        run, proposer, proposal = provision_scenario(admin, scenario)
        if label["case"] == "unhealthy_target":
            admin.execute("UPDATE enterpriseops_workflow.simulator_deployments SET rollback_healthy=false WHERE run_id=%s",
                          (run.scope.run_id,))
    with psycopg.connect(dsn("demo_proposer")) as publisher:
        publish_rollback(publisher, run.scope, proposer, proposal)
    with psycopg.connect(dsn("demo_search_writer")) as writer:
        index_sources(writer, run, encoder)
    token = observer_session(run, dsn, supervised=True)
    endpoint = f"{supervisor}/runs/{run.scope.run_id}/actions/{run.action_id}/observations/{uuid4()}"
    headers = {"Authorization": "Bearer " + token}

    def advance():
        response = requests.post(endpoint, headers=headers, timeout=55)
        response.raise_for_status()
        return response.json()

    proposal_url = f"{origin}/v1/approval-runs/{run.scope.run_id}/proposals/{run.action_id}"
    first = trace = advance()
    if first["status"] == "awaiting_review":
        reviewer = session_token(run, dsn, tenant)
        kind = label["case"]
        requests.post(proposal_url + "/decision",
                      headers={"Authorization": "Bearer " + reviewer}, timeout=8,
                      json={"version": 1, "fingerprint": trace["fingerprint"],
                            "decision": "rejected" if kind == "rejected" else "approved"}).raise_for_status()
        trace = advance()
        if trace["status"] == "awaiting_worker":
            with psycopg.connect(dsn("demo_worker")) as worker:
                run_pending_rollbacks(worker, [run], ledger, demonstrate_evidence_block=kind == "release_changed",
                                      changed_runbook=kind == "runbook_changed")
            trace = advance()
    replay = advance()
    view = requests.get(proposal_url, headers=headers, timeout=8)
    view.raise_for_status()
    delivery = view.json()["delivery"] or {}
    with psycopg.connect(dsn("demo_admin")) as admin:
        release, revision, healthy = admin.execute("""SELECT release, revision, healthy
            FROM enterpriseops_workflow.simulator_deployments WHERE run_id=%s""", (run.scope.run_id,)).fetchone()
        receipts, = admin.execute("SELECT count(*) FROM enterpriseops_workflow.rollback_receipts WHERE run_id=%s",
                                  (run.scope.run_id,)).fetchone()
    history = trace.get("history", {})
    citations = history.get("citations", [])
    known = {ref: version for ref, _, version, _, _ in sources(tenant)}
    refs = [c["source_ref"] for c in citations]
    expected_release = scenario.previous_release if label["revision"] == 2 else scenario.current_release
    checks = {
        "review_gate": first["status"] == "awaiting_review" and bool(first.get("release_reference") and first.get("runbook_reference")),
        "worker_outcome": delivery.get("outcome") == label["worker_outcome"]
                          and (label["case"] != "runbook_changed" or bool(delivery.get("runbook_block"))),
        "terminal_outcome": trace["status"] == label["status"] and trace["events"][-1]["reason"] == label["reason"],
        "simulator_effect": (release, revision, healthy, receipts) == (expected_release, label["revision"], label["healthy"], label["revision"] - 1),
        "historical_evidence": history.get("method") == ("vector" if encoder else "lexical")
                               and label["required_source"] in refs and len(refs) == len(set(refs)) <= 5
                               and all(known.get(c["source_ref"]) == c["source_version"] for c in citations),
        "stable_replay": trace == replay,
    }
    return {"tenant": tenant, "case": label["case"], "completed": all(checks.values()), "checks": checks,
            "status": trace["status"], "reason": trace["events"][-1]["reason"], "release": release, "revision": revision,
            "healthy": healthy, "receipts": receipts, "worker_outcome": delivery.get("outcome"), "history": history}


def evaluate(runtime, supervisor_python, model_dir):
    raw = (API / "examples/incidents/cases.json").read_bytes()
    labels = json.loads(raw)
    encoder = SentenceEncoder(model_dir) if model_dir else None
    results = []
    with TemporaryDirectory(dir="/tmp") as tmp, temporary_database(Path(tmp)) as dsn, ExitStack() as stack:
        provision(dsn, encoder=encoder)
        ledger = Path(tmp) / "evidence.sqlite3"
        seed(ledger)
        port = free_port()
        origin = f"http://127.0.0.1:{port}"
        cli, env = initialize(runtime, API.parent / "incident/incident_runtime.py", origin, dsn)
        api_env = {k: v for k, v in env.items() if not k.startswith("ENTERPRISEOPS_")}
        api_env.update(ENTERPRISEOPS_APPROVALS_DSN=dsn("demo_review"), ENTERPRISEOPS_EVIDENCE_DB=str(ledger))
        if model_dir:
            api_env["ENTERPRISEOPS_EMBEDDING_DIR"] = str(model_dir)
        stack.enter_context(serve([sys.executable, "-m", "uvicorn", "enterpriseops_demo.runbooks:create_app", "--factory",
                                  "--no-access-log", "--port", str(port)], API, api_env, origin + "/health", Event()))
        specialist = stack.enter_context(specialist_service(cli, env))
        supervisor = stack.enter_context(supervisor_service(supervisor_python, origin, specialist))
        for label in labels:
            try:
                result = score_case(label, dsn, origin, supervisor, ledger, encoder)
            except (requests.RequestException, psycopg.Error, KeyError, ValueError) as error:
                result = {"tenant": label["tenant"], "case": label["case"], "completed": False, "error": type(error).__name__}
            results.append(result)
    completed = sum(case["completed"] for case in results)
    return {"source": "synthetic", "execution": "local supervisor, specialist and deterministic rollback worker",
            "retrieval_model": MODEL_ID if encoder else "postgres-english-lexical-v1",
            "labels_sha256": sha256(raw).hexdigest(), "case_count": len(results), "completed": completed,
            "completion_rate": completed / len(results), "cases": results}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-python", required=True, type=Path)
    parser.add_argument("--supervisor-python", required=True, type=Path)
    parser.add_argument("--embedding-dir", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = evaluate(args.runtime_python.absolute(), args.supervisor_python.absolute(),
                      args.embedding_dir.resolve() if args.embedding_dir else None)
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(f"{report['completed']}/{report['case_count']} synthetic incident tasks completed.")
