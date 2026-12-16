"""Exercise the incident runtime against disposable review, worker and checkpoint state."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
from secrets import token_urlsafe
import subprocess
import sys
import time
from tempfile import TemporaryDirectory
from uuid import UUID
from threading import Event

import psycopg
import requests

from enterpriseops_api.simulation.seed import seed
from .__main__ import API, free_port, provision, run_pending_rollbacks, serve, temporary_database
from .incident_graph import initialize, run_command, session_token, specialist_service, supervisor_service


def gemini_app():
    """Loopback-only rehearsal factory. Only the API process receives the provider key."""
    from enterpriseops_api.main import create_app
    from enterpriseops_evals.measure_summaries import Measurement, MODEL
    from .runbooks import demo_policy
    policy = demo_policy(changed=True)

    class RehearsalProvider(Measurement):
        async def request(self, payload):
            started = time.monotonic()
            try:
                return await super().request(payload)
            finally:
                print(f"Gemini decision {self.budget.attempts}: {time.monotonic()-started:.1f}s "
                      f"{self.budget.failure or ''}", file=sys.stderr, flush=True)

    provider = RehearsalProvider("gemini", f"models/{MODEL}", bearer=os.environ.pop("ENTERPRISEOPS_REHEARSAL_KEY"))
    return create_app(Path(os.environ["ENTERPRISEOPS_EVIDENCE_DB"]), summary_provider=provider,
                      approval_dsn=os.environ["ENTERPRISEOPS_APPROVALS_DSN"], runbook_sources=policy.sources,
                      runbook_reader=policy.reader, runbook_origin="synthetic")


def rehearse(python: Path, directory: Path, dsn, supervisor_python=None, fixture_tool=False, *, gemini_key=None):
    runs = provision(dsn)
    recordings = []
    ledger = directory / "evidence.sqlite3"
    seed(ledger)
    port = free_port()
    origin = f"http://127.0.0.1:{port}"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ENTERPRISEOPS_", "LANGSMITH_", "LANGCHAIN_"))}
    cli, graph_env = initialize(python, API.parent / "incident" / "incident_runtime.py", origin, dsn)
    api_env = env | {"ENTERPRISEOPS_APPROVALS_DSN": dsn("demo_review"), "ENTERPRISEOPS_EVIDENCE_DB": str(ledger),
                     "ENTERPRISEOPS_DEMO_CHANGED_RUNBOOK": "1"}
    factory = "enterpriseops_demo.runbooks:create_app"
    if gemini_key:
        factory = "enterpriseops_demo.incident_trace:gemini_app"
        api_env["ENTERPRISEOPS_REHEARSAL_KEY"] = gemini_key
        graph_env["ENTERPRISEOPS_INCIDENT_TOOL_CHOICE"] = "1"
        with psycopg.connect(dsn("demo_admin")) as admin:
            admin.execute("""ALTER TABLE enterpriseops_workflow.evidence_summary_calls
                DROP CONSTRAINT evidence_summary_calls_provider_check,
                ADD CONSTRAINT evidence_summary_calls_provider_check CHECK (
                    provider IN ('synthetic','vertex') OR (provider='gemini' AND purpose='tool_choice'
                    AND target='models/gemini-3.1-flash-lite' AND decision_limit=4))""")
    elif fixture_tool:
        graph_env["ENTERPRISEOPS_INCIDENT_TOOL_CHOICE"] = "1"
        api_env["ENTERPRISEOPS_SUMMARY_PROVIDER"] = "synthetic"
    with serve([sys.executable, "-m", "uvicorn", factory, "--factory", "--no-access-log",
                "--host", "127.0.0.1", "--port", str(port)], API, api_env, origin + "/health", Event()), ExitStack() as stack:
        specialist = stack.enter_context(specialist_service(cli, graph_env)) if supervisor_python else None
        supervisor = stack.enter_context(supervisor_service(supervisor_python, origin, specialist)) if specialist else None
        previous_token = None
        for run in runs:
            command, session_env = run_command(cli, graph_env, run, dsn, "advance", supervisor_url=supervisor)
            token = session_env["ENTERPRISEOPS_REVIEW_TOKEN"]
            if gemini_key:
                if previous_token:
                    time.sleep(61)  # Separate the two four-decision windows.
                with psycopg.connect(dsn("demo_admin")) as admin:
                    count = admin.execute("""UPDATE enterpriseops_workflow.evidence_summary_calls
                        SET provider='gemini', target='models/gemini-3.1-flash-lite'
                        WHERE run_id=%s AND purpose='tool_choice' AND state='ready'""", (run.scope.run_id,)).rowcount
                    if count != 4:
                        raise RuntimeError("Expected four scoped decisions.")

            def advance():
                return json.loads(subprocess.check_output(command, env=session_env, timeout=60 if gemini_key else 30))

            if supervisor_python:
                endpoint = f"{origin}/v1/approval-runs/{run.scope.run_id}/proposals/{run.action_id}/incident-delegations"
                receipt = requests.post(endpoint, headers={"Authorization": f"Bearer {token}"},
                                        json={"operation_id": command[-1]}, timeout=5)
                receipt.raise_for_status()
                # The supervisor receives only the original operation ID after this response is lost.
            trace = advance()
            if supervisor_python:
                assert trace["trace_id"] == receipt.json()["child_id"]
                assert trace["operation_id"] == command[-1]
                assert UUID(trace["trace_id"])
            if fixture_tool:
                decisions = trace["decisions"]
                expected = (["read_release", "read_history", "read_runbook", "request_review"]
                            if run == runs[0] else ["read_runbook"])
                assert [item["selected_tool"] for item in decisions] == expected
                assert len({item["call_id"] for item in decisions}) == len(expected)
                assert all(item["usage"]["totalTokenCount"] == 44 for item in decisions)
                observation = trace["tool_observation"]
                assert observation["provider"] == "synthetic"
                assert observation["selected_tool"] == ("read_release" if run == runs[0] else "read_runbook")
                assert observation["verified"] == (run == runs[0])
            if gemini_key:
                steps = trace["decisions"]
                actions = [d["selected_tool"] for d in steps]
                if not (1 <= len(actions) <= 4 and len(set(actions)) == len(actions)
                        and all(d["provider"] == "gemini" and d["usage"] and d["usage"]["totalTokenCount"] > 0
                                and d["selected_tool"] for d in steps)):
                    raise RuntimeError("Invalid or incomplete Gemini decisions.")
                if run == runs[0] and not ({"read_release", "read_runbook"} <= set(actions)
                                           and actions[-1] == "request_review"):
                    raise RuntimeError("Model did not reach the review gate.")
            if run == runs[0]:
                assert trace["status"] == "awaiting_review"
                assert advance() == trace
                path = f"{origin}/v1/approval-runs/{run.scope.run_id}/proposals/{run.action_id}"
                headers = {"Authorization": f"Bearer {token}"}
                view = requests.get(path, headers=headers, timeout=5).json()
                assert view["can_decide"] is False
                reviewer = session_token(run, dsn, run.scope.tenant_id)
                decision = {"version": view["proposal"]["version"], "fingerprint": trace["fingerprint"], "decision": "approved"}
                assert requests.post(path + "/decision", headers=headers, timeout=5, json=decision).status_code == 403
                requests.post(path + "/decision", headers={"Authorization": f"Bearer {reviewer}"},
                              timeout=5, json=decision).raise_for_status()
                assert advance()["status"] == "awaiting_worker"
                with psycopg.connect(dsn("demo_worker")) as worker:
                    run_pending_rollbacks(worker, [run], ledger)
                trace = advance()
                assert trace["status"] == "resolved" and trace["task_id"]
                assert [item["status"] for item in trace["events"]] == ["awaiting_review", "awaiting_worker", "resolved"]
            else:
                assert trace["status"] == "escalated"
                if gemini_key:
                    assert trace["events"][-1]["reason"] in {"selected_evidence_unverified", "model_requested_escalation"}
                else:
                    assert trace["events"][-1]["reason"] == ("selected_evidence_unverified" if fixture_tool else "runbook_missing_or_changed")
            assert advance() == trace
            if previous_token:
                foreign = subprocess.run(command, env=session_env | {"ENTERPRISEOPS_REVIEW_TOKEN": previous_token},
                                         capture_output=True, timeout=30)
                assert foreign.returncode != 0 and b"401" in foreign.stderr and not foreign.stdout
            previous_token = token
            if fixture_tool or gemini_key:
                with psycopg.connect(dsn("demo_admin")) as admin:
                    usage = admin.execute("""SELECT summary, (usage->>'totalTokenCount')::integer
                        FROM enterpriseops_workflow.evidence_summary_calls
                        WHERE run_id=%s AND started_at IS NOT NULL ORDER BY decision_step""",
                        (run.scope.run_id,)).fetchall()
                if usage != [(d["selected_tool"], d["usage"]["totalTokenCount"]) for d in trace["decisions"]]:
                    raise RuntimeError("Replay and provider usage disagree.")
                # Export only the verified action sequence, never credentials, prompts or source identifiers.
                recordings.append({"tenant": run.scope.tenant_id, "outcome": trace["status"], "steps": [
                    {"action": item["selected_tool"], "verified": item.get("verified"),
                     "matches": int(item["matches"]) if "matches" in item else None}
                    for item in trace["decisions"]
                ]})
            if gemini_key:
                recordings[-1].update(provider="Gemini Developer API", model="gemini-3.1-flash-lite",
                                      tokens_by_step=[tokens for _, tokens in usage])
                print(json.dumps(recordings[-1]), flush=True)
            else:
                print(json.dumps(trace), flush=True)
            denied = subprocess.run(command, env=session_env | {"ENTERPRISEOPS_REVIEW_TOKEN": token_urlsafe(32)},
                                    capture_output=True, timeout=30)
            assert denied.returncode != 0 and not denied.stdout and b"401" in denied.stderr
    return recordings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-python", required=True, type=Path)
    parser.add_argument("--supervisor-python", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--fixture-tool-choice", action="store_true")
    mode.add_argument("--gemini", action="store_true", help="Use a free-tier key on stdin for up to eight decisions")
    parser.add_argument("--decision-output", type=Path, help="Write a sanitized fixture replay")
    args = parser.parse_args()
    if args.decision_output and not (args.fixture_tool_choice or args.gemini):
        parser.error("Decision recordings require a tool provider.")
    key = sys.stdin.readline().strip() if args.gemini else None
    if args.gemini and (not key or not args.supervisor_python or not __debug__):
        parser.error("Gemini verification requires a key, supervisor and enabled assertions.")
    with TemporaryDirectory(dir="/tmp", prefix="eops-incident-") as temp, temporary_database(Path(temp)) as dsn:
        recordings = rehearse(args.runtime_python.absolute(), Path(temp), dsn, args.supervisor_python,
                              args.fixture_tool_choice, gemini_key=key)
    if args.decision_output:
        args.decision_output.write_text(json.dumps(recordings, indent=2) + "\n")


if __name__ == "__main__":
    main()
