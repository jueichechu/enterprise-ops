"""Compare release context and scoped Redis reuse with a deterministic provider fixture."""
import argparse
from dataclasses import replace
import json
from time import time_ns
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from fastapi.testclient import TestClient
import psycopg

from enterpriseops_api.inference.evidence_summary import release_facts
from enterpriseops_api.main import create_app
from enterpriseops_api.simulation.seed import seed
from enterpriseops_api.simulation.simulator import publish_rollback
from enterpriseops_api.inference.summary_cache import configured_cache
from enterpriseops_api.inference.summary_provider import SummaryProvider
from enterpriseops_demo.__main__ import SCENARIOS, provision, provision_scenario, temporary_database
from enterpriseops_demo.incident_graph import observer_session


def assign(dsn, run, proposal, proposer, group, provider=None):
    with psycopg.connect(dsn("demo_proposer")) as publisher:
        fingerprint = publish_rollback(publisher, run.scope, proposer, proposal)
    assigned = replace(run, action_id=proposal.action_id)
    token = observer_session(assigned, dsn, supervised=False, fixture_summary=True)
    with psycopg.connect(dsn("demo_admin")) as admin:
        admin.execute("""UPDATE enterpriseops_workflow.evidence_summary_calls SET reuse_group=%s, provider=%s, target=%s
            WHERE run_id=%s AND action_id=%s AND fingerprint=%s""",
            (group, provider.mode if provider else "synthetic", provider.target if provider else "fixture-v1",
             run.scope.run_id, proposal.action_id, fingerprint))
    path = f"/v1/approval-runs/{run.scope.run_id}/proposals/{proposal.action_id}/evidence-summary/{fingerprint}"
    return path, {"Authorization": "Bearer " + token}


def evaluate(dsn, ledger, cache, *, measurement=None, refresh=True):
    cache.ping()
    provision(dsn)
    if measurement and measurement.mode == "gemini":
        # Only the disposable benchmark database admits the developer API.
        with psycopg.connect(dsn("demo_admin")) as admin:
            admin.execute("""ALTER TABLE enterpriseops_workflow.evidence_summary_calls
                DROP CONSTRAINT evidence_summary_calls_provider_check,
                ADD CONSTRAINT evidence_summary_calls_provider_check CHECK (
                    provider IN ('synthetic','vertex') OR
                    (provider='gemini' AND purpose='summary' AND target='models/gemini-3.1-flash-lite'))""")
    seed(ledger)
    results = []
    for name in ("baseline", "compact", "compact_redis"):
        provider = replace(measurement, compact=name != "baseline") if measurement else SummaryProvider(
            "synthetic", "fixture-v1", compact=name != "baseline")
        api = create_app(ledger, approval_dsn=dsn("demo_review"), summary_provider=provider,
                         summary_cache=cache if name == "compact_redis" else None)
        rows = []
        with TestClient(api) as client:
            for scenario in SCENARIOS:
                with psycopg.connect(dsn("demo_admin")) as admin:
                    run, proposer, template = provision_scenario(admin, scenario)
                _, facts, _ = release_facts(ledger, run.scope, template)
                payload = provider.summary_payload(facts)
                texts = [payload["systemInstruction"]["parts"][0]["text"], payload["contents"][0]["parts"][0]["text"]]
                size = sum(len(text.encode()) for text in texts)
                group = uuid4()
                phases = ("cold", "repeat", "refresh") if refresh else ("cold", "repeat")
                for phase in phases:
                    # The measured workload has one explicit refresh, keeping dispatches at 5+5+3.
                    if measurement and phase == "refresh" and scenario == SCENARIOS[-1]:
                        continue
                    if phase == "refresh":
                        group = uuid4()
                    proposal = template.model_copy(update={"action_id": uuid4(), "operation_id": uuid4()})
                    path, headers = assign(dsn, run, proposal, proposer, group, provider)
                    if measurement:
                        measurement.pace()
                    started = time_ns()
                    response = client.post(path, headers=headers)
                    ended = time_ns()
                    response.raise_for_status()
                    receipt = response.json()
                    replay = client.post(path, headers=headers)
                    replay.raise_for_status()
                    if replay.json() != receipt:
                        raise ValueError("Duplicate submission changed its receipt.")
                    passed = receipt["state"] == "completed" and all(v in receipt["summary"] for v in facts.values())
                    rows.append({"tenant": scenario.tenant, "phase": phase, "facts_preserved": passed,
                                 "reused": bool(receipt["reused_from"]), "input_bytes": size if not receipt["reused_from"] else 0})
                    if measurement:
                        measurement.record(rows[-1], receipt, facts, started, ended, name)
        with psycopg.connect(dsn("demo_admin")) as admin:
            attempts, hits, usage = admin.execute("""SELECT count(started_at), count(reused_from), count(usage)
                FROM enterpriseops_workflow.evidence_summary_calls WHERE provider=%s AND purpose='summary'""",
                (provider.mode,)).fetchone()
        prior = sum(r["provider_calls"] for r in results)
        prior_hits = sum(r["cache_hits"] for r in results)
        if attempts != usage or attempts - prior + hits - prior_hits != len(rows):
            raise ValueError("Usage ledger disagrees with the completed workload.")
        if any((provider.mode == "synthetic" and not r["facts_preserved"])
               or r["reused"] != (name == "compact_redis" and r["phase"] == "repeat")
               for r in rows):
            raise ValueError("Unexpected summary quality or cache behavior.")
        results.append({"variant": name, "provider_calls": attempts - prior, "cache_hits": hits - prior_hits,
                        "prompt_text_bytes": sum(r["input_bytes"] for r in rows), "requests": rows})
    if measurement:
        return measurement.report(results)
    return {"source": "synthetic provider, local Redis and PostgreSQL", "model_tokens": None,
            "inference_cost": None, "variants": results}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    cache = configured_cache()
    if cache is None:
        parser.error("Set ENTERPRISEOPS_SUMMARY_REDIS_URL to a disposable Redis instance.")
    with cache, TemporaryDirectory(dir="/tmp") as tmp, temporary_database(Path(tmp)) as dsn:
        result = evaluate(dsn, Path(tmp) / "ledger.sqlite3", cache)
    args.output.write_text(json.dumps(result, indent=2) + "\n")
