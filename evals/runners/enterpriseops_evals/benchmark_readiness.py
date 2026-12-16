"""Compare the two readiness execution paths on identical stored aggregate profiles."""
import argparse
from contextlib import ExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
from statistics import median
import sys
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic
from uuid import uuid4

import psycopg
import requests

from enterpriseops_api.integrations.bigquery_readiness import Contract, Metadata, assess
from enterpriseops_api.readiness.readiness_stages import record_profile
from enterpriseops_api.simulation.seed import seed
from enterpriseops_demo.__main__ import API, assign_readiness, free_port, provision, serve, temporary_database
from .benchmark import baseline_service
from enterpriseops_demo.incident_graph import supervisor_service


def profiles(runs):
    examples = API / "examples/readiness"
    for run, name in zip(runs, ("northstar", "contoso"), strict=True):
        contract = Contract.model_validate_json((examples/f"{name}.contract.json").read_bytes())
        for file in sorted(examples.glob(f"{name}.*metadata.json")):
            source = Metadata.model_validate_json(file.read_bytes())
            yield run, file.name, contract, assess(contract, source, source="synthetic")


def compare(directory, dsn, supervisor_python, reviewer_python):
    runs = provision(dsn)
    ledger = directory / "ledger.sqlite3"
    seed(ledger)
    port = free_port()
    origin = f"http://127.0.0.1:{port}"
    env = {k: os.environ[k] for k in ("HOME", "PATH")}
    env.update(ENTERPRISEOPS_APPROVALS_DSN=dsn("demo_review"), ENTERPRISEOPS_EVIDENCE_DB=str(ledger))
    rows = []
    with ExitStack() as stack:
        stack.enter_context(serve([sys.executable, "-m", "uvicorn", "enterpriseops_demo.runbooks:create_app",
                                   "--factory", "--no-access-log", "--port", str(port)], API, env, origin+"/health", Event()))
        baseline = stack.enter_context(baseline_service(supervisor_python, origin))
        delegated = stack.enter_context(supervisor_service(supervisor_python, origin, reviewer_python=reviewer_python))
        for run, name, contract, profile in profiles(runs):
            row = {"profile": name, "sha256": sha256((API/"examples/readiness"/name).read_bytes()).hexdigest()}
            for variant, host in (("adk", baseline), ("adk_crewai", delegated)):
                assessment = uuid4()
                with psycopg.connect(dsn("demo_readiness")) as writer:
                    record_profile(writer, contract, run.scope.run_id, run.action_id, assessment, profile)
                token = assign_readiness(dsn, run, assessment)
                url = f"{host}/runs/{run.scope.run_id}/actions/{run.action_id}/readiness/{assessment}"
                headers = {"Authorization": "Bearer " + token}
                start = monotonic()
                reply = requests.post(url, headers=headers, timeout=55)
                elapsed = round(1000 * (monotonic() - start), 2)
                reply.raise_for_status()
                replay = requests.post(url, headers=headers, timeout=55)
                replay.raise_for_status()
                if reply.json() != replay.json():
                    raise ValueError("Replayed readiness report changed.")
                row[variant] = {"review": reply.json()["review"], "elapsed_ms": elapsed}
            row["matching"] = row["adk"]["review"] == row["adk_crewai"]["review"]
            rows.append(row)
    return {"source": "synthetic development profiles", "count": len(rows), "matching": sum(r["matching"] for r in rows),
            "median_ms": {v: median(r[v]["elapsed_ms"] for r in rows) for v in ("adk", "adk_crewai")}, "rows": rows}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--supervisor-python", type=Path, required=True)
    parser.add_argument("--reviewer-python", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    with TemporaryDirectory(dir="/tmp") as tmp, temporary_database(Path(tmp)) as dsn:
        result = compare(Path(tmp), dsn, args.supervisor_python, args.reviewer_python)
    args.output.write_text(json.dumps(result, indent=2) + "\n")
