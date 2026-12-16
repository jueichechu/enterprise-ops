"""Score delegated incident runs against labeled outcomes and actual simulator effects."""
import argparse
from contextlib import ExitStack
from hashlib import sha256
import json
from pathlib import Path
import sys
from time import monotonic
from tempfile import TemporaryDirectory
from threading import Event
from uuid import uuid4

import psycopg
import requests

from enterpriseops_api.retrieval.embeddings import MODEL_ID, SentenceEncoder
from enterpriseops_api.simulation.seed import seed
from enterpriseops_api.simulation.simulator import publish_rollback
from enterpriseops_demo.__main__ import API, SCENARIOS, Scenario, free_port, provision, provision_scenario, run_pending_rollbacks, serve, temporary_database
from enterpriseops_demo.incident_graph import initialize, observer_session, session_token, specialist_service, supervisor_service
from enterpriseops_demo.retrieval import index_sources, sources
from . import benchmark_data
from enterpriseops_api.incidents.runbook_policy import runbook_reference
from enterpriseops_api.retrieval.source_index import replace_sources


def score_case(label, dsn, origin, supervisor, ledger, encoder, observed_calls=None, fixture_summary=False, *, react=False):
    tenant = label["tenant"]
    books = pin = None
    if "incident" in label:
        scenario = Scenario(tenant, tenant, label["incident"], label["service"], label["current"], label["previous"])
        books = benchmark_data.policy()
        pin = runbook_reference(books.reader(books.sources[tenant, "demo", scenario.incident]))
    else:
        scenario = next(s for s in SCENARIOS if s.tenant == tenant)
    with psycopg.connect(dsn("demo_admin")) as admin:
        run, proposer, proposal = provision_scenario(admin, scenario, runbook_pin=pin)
        if label["case"] == "unhealthy_target":
            admin.execute("UPDATE enterpriseops_workflow.simulator_deployments SET rollback_healthy=false WHERE run_id=%s",
                          (run.scope.run_id,))
    with psycopg.connect(dsn("demo_proposer")) as publisher:
        publish_rollback(publisher, run.scope, proposer, proposal)
    with psycopg.connect(dsn("demo_search_writer")) as writer:
        if books:
            documents = benchmark_data.dataset()[2][tenant]
            replace_sources(writer, run.scope, run.action_id, documents, encoder)
        else:
            documents = list(sources(tenant))
            index_sources(writer, run, encoder)
    token = observer_session(run, dsn, supervised=True, fixture_summary=fixture_summary,
                             fixture_tool=react, decision_limit=4 if react else 1)
    operation_id = uuid4()
    endpoint = f"{supervisor}/runs/{run.scope.run_id}/actions/{run.action_id}/observations/{operation_id}"
    headers = {"Authorization": "Bearer " + token}

    def advance():
        if observed_calls is not None:
            key = (str(run.scope.run_id), str(operation_id))
            observed_calls[key] = observed_calls.get(key, 0) + 1
        response = requests.post(endpoint, headers=headers, timeout=55)
        response.raise_for_status()
        return response.json()

    proposal_url = f"{origin}/v1/approval-runs/{run.scope.run_id}/proposals/{run.action_id}"
    start = monotonic()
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
                                      changed_runbook=kind == "runbook_changed", runbook_policy=books)
            trace = advance()
    replay = advance()
    elapsed = round(1000 * (monotonic() - start), 2)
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
    known = {ref: version for ref, _, version, _, _ in documents}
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
    if fixture_summary:
        call = first.get("evidence_summary", {})
        checks["summary_accounting"] = (call.get("state") == "completed" and call.get("provider") == "synthetic"
                                        and (call.get("usage") or {}).get("totalTokenCount") == 64
                                        and call == replay.get("evidence_summary"))
    correlation = {"run_id": str(run.scope.run_id), "operation_id": str(operation_id)} if observed_calls is not None else {}
    if react:
        decisions = first.get("decisions", [])
        actions = [step["selected_tool"] for step in decisions]
        checks["bounded_decisions"] = (1 <= len(actions) <= 4 and len(actions) == len(set(actions))
                                       and actions[-1] == "request_review" and decisions == replay.get("decisions"))
        correlation.update(actions=actions, thread=trace["trace_id"])
        with psycopg.connect(dsn("demo_admin")) as admin:
            attempts, tokens = admin.execute("""SELECT count(*), sum((usage->>'totalTokenCount')::int)
                FROM enterpriseops_workflow.evidence_summary_calls
                WHERE run_id=%s AND started_at IS NOT NULL""", (run.scope.run_id,)).fetchone()
        checks["decision_usage"] = (attempts == len(actions) and tokens == sum(
            item["usage"]["totalTokenCount"] for item in decisions))
        correlation.update(attempts=attempts, tokens=tokens)
    if books:
        correlation.update(incident=scenario.incident, elapsed_ms=elapsed)
    return {**correlation, "tenant": tenant, "case": label["case"], "completed": all(checks.values()), "checks": checks,
            "status": trace["status"], "reason": trace["events"][-1]["reason"], "release": release, "revision": revision,
            "healthy": healthy, "receipts": receipts, "worker_outcome": delivery.get("outcome"), "history": history}


def evaluate(runtime, supervisor_python, model_dir, trace_output=None, fixture_summary=False):
    raw = (benchmark_data.DATASETS / "cases.json").read_bytes()
    labels = json.loads(raw)
    encoder = SentenceEncoder(model_dir) if model_dir else None
    results = []
    observed_calls = {}
    with TemporaryDirectory(dir="/tmp") as tmp, temporary_database(Path(tmp)) as dsn, ExitStack() as stack:
        provision(dsn, encoder=encoder)
        ledger = Path(tmp) / "evidence.sqlite3"
        seed(ledger)
        port = free_port()
        origin = f"http://127.0.0.1:{port}"
        cli, env = initialize(runtime, API.parent / "incident/incident_runtime.py", origin, dsn)
        api_env = {k: v for k, v in env.items() if not k.startswith("ENTERPRISEOPS_")}
        api_env.update(ENTERPRISEOPS_APPROVALS_DSN=dsn("demo_review"), ENTERPRISEOPS_EVIDENCE_DB=str(ledger))
        if fixture_summary:
            api_env["ENTERPRISEOPS_SUMMARY_PROVIDER"] = "synthetic"
            env["ENTERPRISEOPS_EVIDENCE_SUMMARIES"] = "1"
        if model_dir:
            api_env["ENTERPRISEOPS_EMBEDDING_DIR"] = str(model_dir)
        stack.enter_context(serve([sys.executable, "-m", "uvicorn", "enterpriseops_demo.runbooks:create_app", "--factory",
                                  "--no-access-log", "--port", str(port)], API, api_env, origin + "/health", Event()))
        endpoint = None
        if trace_output:
            from .workflow_traces import collector, save_traces
            endpoint, records = stack.enter_context(collector())
            env = {k: v for k, v in env.items() if not k.startswith("OTEL_")}
            env["ENTERPRISEOPS_TRACE_ENDPOINT"] = endpoint
        specialist = stack.enter_context(specialist_service(cli, env))
        supervisor = stack.enter_context(supervisor_service(supervisor_python, origin, specialist, trace_endpoint=endpoint))
        for label in labels:
            try:
                result = score_case(label, dsn, origin, supervisor, ledger, encoder, observed_calls if trace_output else None, fixture_summary)
            except (requests.RequestException, psycopg.Error, KeyError, ValueError) as error:
                result = {"tenant": label["tenant"], "case": label["case"], "completed": False, "error": type(error).__name__}
            results.append(result)
        accounting = {}
        if fixture_summary:
            with psycopg.connect(dsn("demo_admin")) as admin:
                attempts, reported, tokens = admin.execute("""SELECT count(*),count(usage->>'totalTokenCount'),
                    sum((usage->>'totalTokenCount')::integer) FROM enterpriseops_workflow.evidence_summary_calls
                    WHERE provider='synthetic' AND started_at IS NOT NULL""").fetchone()
            accounting["summary_usage"] = {"source": "synthetic fixture", "attempts": attempts,
                "attempts_with_reported_total": reported, "reported_total_tokens": tokens, "inference_cost": None}
    if trace_output:
        save_traces(trace_output, records, observed_calls)
    completed = sum(case["completed"] for case in results)
    return {**accounting, "source": "synthetic", "execution": "local supervisor, specialist and deterministic rollback worker",
            "retrieval_model": MODEL_ID if encoder else "postgres-english-lexical-v1",
            "labels_sha256": sha256(raw).hexdigest(), "case_count": len(results), "completed": completed,
            "completion_rate": completed / len(results), "cases": results}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-python", required=True, type=Path)
    parser.add_argument("--supervisor-python", required=True, type=Path)
    parser.add_argument("--embedding-dir", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--fixture-summaries", action="store_true")
    parser.add_argument("--trace-output", type=Path, help="Verify local cross-service spans and save their timings")
    args = parser.parse_args()
    if args.trace_output and args.trace_output.resolve() == args.output.resolve():
        parser.error("--trace-output and --output require different files")
    report = evaluate(args.runtime_python.absolute(), args.supervisor_python.absolute(),
                      args.embedding_dir.resolve() if args.embedding_dir else None, args.trace_output, args.fixture_summaries)
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(f"{report['completed']}/{report['case_count']} synthetic incident tasks completed.")
