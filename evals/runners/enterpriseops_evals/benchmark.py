"""Run the frozen benchmark against disposable PostgreSQL and isolated workflow services."""
import argparse
from contextlib import ExitStack, contextmanager
from importlib.metadata import version
import json
import os
from pathlib import Path
from random import Random
from statistics import mean, median
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event

from fastapi.testclient import TestClient
import psycopg
import requests

from enterpriseops_api.retrieval.embeddings import MODEL_ID, SentenceEncoder
from enterpriseops_api.main import create_app
from enterpriseops_api.simulation.seed import seed
from enterpriseops_api.retrieval.source_index import replace_sources
from . import benchmark_data as data
from enterpriseops_demo.__main__ import API, free_port, provision, serve, temporary_database
from .evaluate_incidents import score_case
from enterpriseops_demo.incident_graph import initialize, session_token, specialist_service, supervisor_service


def interval(values, group_size):
    groups = [mean(values[i:i + group_size]) for i in range(0, len(values), group_size)]
    rng = Random(42)
    samples = sorted(mean(rng.choices(groups, k=len(groups))) for _ in range(2000))
    return [round(samples[i], 4) for i in (50, 1949)]


def retrieval(dsn, runs, encoder, directory):
    _, queries, documents = data.dataset()
    scores = {"lexical": [], "vector": []}
    results = []
    with TestClient(create_app(directory/"ledger", approval_dsn=dsn("demo_review"), encoder=encoder)) as client:
        for run in runs:
            tenant = run.scope.tenant_id
            allowed = {row[0]: row[2] for row in documents[tenant]}
            with psycopg.connect(dsn("demo_search_writer")) as writer:
                replace_sources(writer, run.scope, run.action_id, documents[tenant], encoder)
            token = session_token(run, dsn, tenant)
            url = f"/v1/approval-runs/{run.scope.run_id}/proposals/{run.action_id}/search"
            for q in queries:
                if q["tenant"] != tenant:
                    continue
                row = dict(q)
                for method, measurements in scores.items():
                    reply = client.get(url, params={"q": q["query"], "method": method},
                                       headers={"Authorization": "Bearer " + token})
                    reply.raise_for_status()
                    hits = reply.json()
                    ranked = [h["source_ref"] for h in hits]
                    if len(set(ranked)) != len(ranked) or len(ranked) > 5 or any(
                            allowed.get(h["source_ref"]) != h["source_version"] for h in hits):
                        raise ValueError("Invalid search scope or source version.")
                    recall = len(set(ranked).intersection(q["relevant"])) / len(q["relevant"])
                    measurements.append(recall)
                    row[method] = ranked
                results.append(row)
    if len(results) != len(queries):
        raise ValueError("Incomplete evaluation.")
    deltas = [v - k for v, k in zip(scores["vector"], scores["lexical"], strict=True)]
    return {"count": len(results), "recall_at_5": {k: mean(v) for k, v in scores.items()},
            "paired_delta_interval_95": interval(deltas, 5), "rows": results}


@contextmanager
def baseline_service(python, origin):
    port = free_port()
    env = {k: os.environ[k] for k in ("HOME", "PATH")}
    env.update(PYTHONPATH=str(API / "src"), ENTERPRISEOPS_API_URL=origin)
    base = f"http://127.0.0.1:{port}"
    with serve([str(python.absolute()), "-m", "uvicorn", "benchmark_service:app", "--host", "127.0.0.1",
                "--port", str(port), "--no-access-log"], API.parent / "supervisor", env, base + "/health", Event()):
        yield base


def incidents(dsn, directory, encoder, args, baseline):
    ledger = directory/"ledger.sqlite3"
    seed(ledger)
    data.seed_cases(ledger)
    port = free_port()
    origin = f"http://127.0.0.1:{port}"
    api_env = {k: os.environ[k] for k in ("HOME", "PATH")}
    api_env.update(ENTERPRISEOPS_APPROVALS_DSN=dsn("demo_review"), ENTERPRISEOPS_EVIDENCE_DB=str(ledger),
                   ENTERPRISEOPS_EMBEDDING_DIR=str(args.embedding_dir.resolve()))
    react = args.suite == "react"
    if react:
        api_env["ENTERPRISEOPS_SUMMARY_PROVIDER"] = "synthetic"
    rows = []
    with ExitStack() as stack:
        stack.enter_context(serve([sys.executable, "-m", "uvicorn", "enterpriseops_evals.benchmark_data:create_app",
                                   "--factory", "--no-access-log", "--port", str(port)], API, api_env, origin+"/health", Event()))
        if baseline:
            supervisor = stack.enter_context(baseline_service(args.supervisor_python, origin))
        else:
            cli, env = initialize(args.runtime_python.absolute(), API.parent/"incident/incident_runtime.py", origin, dsn)
            if react:
                env["ENTERPRISEOPS_INCIDENT_TOOL_CHOICE"] = "1"
                env["ENTERPRISEOPS_PRUNE_STATE"] = "0" if args.unpruned else "1"
            specialist = stack.enter_context(specialist_service(cli, env))
            supervisor = stack.enter_context(supervisor_service(args.supervisor_python, origin, specialist))
        for label in data.dataset()[0]:
            try:
                result = score_case(label, dsn, origin, supervisor, ledger, encoder, react=react)
                row = {"id": label["incident"], "status": result["status"], "elapsed_ms": result["elapsed_ms"],
                       "failed": [k for k, passed in result["checks"].items() if not passed]}
                if react:
                    row.update(actions=result["actions"], thread=result["thread"], calls=result["attempts"],
                               tokens=result["tokens"], citations=result["history"]["citations"])
            except (requests.RequestException, psycopg.Error, KeyError, ValueError) as error:
                row = {"id": label["incident"], "failed": [type(error).__name__]}
            rows.append(row)
            if len(rows) % 20 == 0:
                print(len(rows), "cases scored", flush=True)
    if react:
        if any("thread" not in row for row in rows):
            raise RuntimeError("Incomplete benchmark. Cannot compare checkpoint histories.")
        threads = [row.pop("thread") for row in rows]
        raw = subprocess.check_output([cli[0], str(API.parent/"incident"/"state_sizes.py")],
                                      env=env, text=True, input=json.dumps(threads), timeout=90)
        for row, sizes in zip(rows, json.loads(raw), strict=True):
            row.update(sizes)
    passed = [int(not row["failed"]) for row in rows]
    durations = [r["elapsed_ms"] for r in rows if "elapsed_ms" in r]
    return {"count": len(rows), "completed": sum(passed), "completion_rate": mean(passed),
            "interval_95": interval(passed, 3), "median_ms": median(durations) if durations else None, "rows": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", choices=["search", "delegated", "baseline", "react"])
    parser.add_argument("--embedding-dir", required=True, type=Path)
    parser.add_argument("--supervisor-python", type=Path)
    parser.add_argument("--runtime-python", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--unpruned", action="store_true", help="Use the original full-state ReAct checkpoints")
    args = parser.parse_args()
    if args.unpruned and args.suite != "react":
        parser.error("--unpruned requires the react suite")
    if args.suite != "search" and not args.supervisor_python:
        parser.error("Incident suites require --supervisor-python.")
    if args.suite in ("delegated", "react") and not args.runtime_python:
        parser.error("The incident specialist requires --runtime-python.")
    data.verify()
    encoder = SentenceEncoder(args.embedding_dir)
    with TemporaryDirectory(dir="/tmp") as tmp, temporary_database(Path(tmp)) as dsn:
        runs = provision(dsn, encoder=encoder)
        result = retrieval(dsn, runs, encoder, Path(tmp)) if args.suite == "search" else incidents(
            dsn, Path(tmp), encoder, args, args.suite == "baseline")
    if args.suite == "react":
        result.update(pruned=not args.unpruned, totals={
            k: sum(row[k] for row in result["rows"])
            for k in ("terminal_bytes", "peak_bytes", "checkpoint_bytes", "snapshots", "calls", "tokens")
        })
    result.update(suite=args.suite, source="local synthetic", inputs=data.signature(), model=MODEL_ID,
                  onnxruntime=version("onnxruntime"))
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    print({k: v for k, v in result.items() if k != "rows"})


if __name__ == "__main__":
    main()
