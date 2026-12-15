"""Run the optional incident graph using only disposable demo credentials."""
from contextlib import contextmanager, ExitStack
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from secrets import token_urlsafe
from uuid import uuid4
from threading import Event
import os
from pathlib import Path
import subprocess

import psycopg
from psycopg.conninfo import make_conninfo

from .identity import ISSUER


def initialize(python, runtime_script, origin, dsn):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ENTERPRISEOPS_", "LANGSMITH_", "LANGCHAIN_"))}
    with psycopg.connect(dsn("demo_admin"), autocommit=True) as admin:
        admin.execute("CREATE ROLE demo_graph LOGIN")
        admin.execute("CREATE ROLE demo_checkpoint_owner LOGIN")
        admin.execute("CREATE DATABASE incident_checkpoints OWNER demo_checkpoint_owner")
    graph_env = env | {"ENTERPRISEOPS_API_URL": origin, "ENTERPRISEOPS_INCIDENT_CHECKPOINT_DSN":
                       make_conninfo(dsn("demo_graph"), dbname="incident_checkpoints")}
    cli = [str(python), str(runtime_script)]
    owner_env = env | {"ENTERPRISEOPS_INCIDENT_CHECKPOINT_DSN":
                       make_conninfo(dsn("demo_checkpoint_owner"), dbname="incident_checkpoints")}
    subprocess.run([*cli, "setup", "--database", "incident_checkpoints", "--runtime-role", "demo_graph"],
                   env=owner_env, check=True, timeout=30)
    return cli, graph_env


def session_token(run, dsn, subject):
    token = token_urlsafe(32)
    with psycopg.connect(dsn("demo_identity")) as issuer:
        expiry, = issuer.execute(
            "SELECT enterpriseops_workflow.issue_identity_review_session(%s,%s,%s,%s,%s)",
            (ISSUER, subject, run.scope.run_id, sha256(token.encode()).digest(),
             datetime.now(timezone.utc) + timedelta(minutes=10)),
        ).fetchone()
        if expiry is None:
            raise RuntimeError("Demo identity has no assignment for this incident.")
    return token


@contextmanager
def specialist_service(cli, graph_env):
    from .__main__ import free_port, serve
    port = free_port()
    origin = f"http://127.0.0.1:{port}"
    key = token_urlsafe(32)
    with serve([cli[0], "-m", "uvicorn", "service:from_environment", "--factory", "--port", str(port),
                "--host", "127.0.0.1", "--no-access-log"], Path(cli[1]).parent,
               graph_env | {"ENTERPRISEOPS_SPECIALIST_KEY": key}, origin + "/health", Event()):
        yield origin, key


@contextmanager
def supervisor_service(python, api_origin, specialist=None, reviewer_python=None, *, trace_endpoint=None):
    from .__main__ import free_port, serve
    port = free_port()
    origin = f"http://127.0.0.1:{port}"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ENTERPRISEOPS_", "LANGSMITH_", "LANGCHAIN_"))}
    env["ENTERPRISEOPS_API_URL"] = api_origin
    if trace_endpoint:
        env = {k: v for k, v in env.items() if not k.startswith("OTEL_")}
        env["ENTERPRISEOPS_TRACE_ENDPOINT"] = trace_endpoint
    if specialist:
        env.update(ENTERPRISEOPS_SPECIALIST_URL=specialist[0], ENTERPRISEOPS_SPECIALIST_KEY=specialist[1])
    if reviewer_python:
        env["ENTERPRISEOPS_READINESS_PYTHON"] = str(Path(reviewer_python).absolute())
    with serve([str(Path(python).absolute()), "-m", "uvicorn", "service:from_environment", "--factory", "--port", str(port),
                "--host", "127.0.0.1", "--no-access-log"], Path(__file__).resolve().parents[3] / "supervisor",
               env, origin + "/health", Event()):
        yield origin


def observer_session(run, dsn, *, supervised, fixture_summary=False, fixture_tool=False, decision_limit=1):
    if type(decision_limit) is not int or not 1 <= decision_limit <= (5 if fixture_tool else 1):
        raise ValueError("Invalid tool allowance.")
    subject = run.scope.tenant_id + "-graph"
    with psycopg.connect(dsn("demo_admin")) as admin:
        admin.execute("""INSERT INTO enterpriseops_workflow.identity_run_memberships
                         (issuer, subject, tenant_id, environment, run_id, principal_id)
                         VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (issuer, subject, run_id) DO NOTHING""", (ISSUER, subject, *run.scope.key, uuid4()))
        if supervised:
            admin.execute("""INSERT INTO enterpriseops_workflow.incident_supervisors
                SELECT tenant_id, environment, run_id, principal_id FROM enterpriseops_workflow.identity_run_memberships
                 WHERE issuer=%s AND subject=%s AND run_id=%s ON CONFLICT DO NOTHING""",
                          (ISSUER, subject, run.scope.run_id))
        if fixture_summary or fixture_tool:
            admin.execute("""INSERT INTO enterpriseops_workflow.evidence_summary_calls
                (tenant_id,environment,run_id,action_id,fingerprint,principal_id,provider,target,purpose,decision_step,decision_limit)
                SELECT p.tenant_id,p.environment,p.run_id,p.action_id,p.fingerprint,m.principal_id,'synthetic','fixture-v1',%s,step,%s
                FROM enterpriseops_workflow.rollback_proposals p
                JOIN enterpriseops_workflow.identity_run_memberships m USING (tenant_id,environment,run_id)
                CROSS JOIN generate_series(1,%s) AS step
                WHERE p.run_id=%s AND p.action_id=%s AND m.issuer=%s AND m.subject=%s ON CONFLICT DO NOTHING""",
                ("tool_choice" if fixture_tool else "summary", decision_limit, decision_limit,
                 run.scope.run_id, run.action_id, ISSUER, subject))
    return session_token(run, dsn, subject)


def run_command(cli, graph_env, run, dsn, mode, supervisor_python=None, specialist=None, *, supervisor_url=None):
    token = observer_session(run, dsn, supervised=bool(supervisor_python or supervisor_url),
                             decision_limit=4 if graph_env.get("ENTERPRISEOPS_INCIDENT_TOOL_CHOICE") == "1" else 1,
                             fixture_tool=graph_env.get("ENTERPRISEOPS_INCIDENT_TOOL_CHOICE") == "1",
                             fixture_summary=graph_env.get("ENTERPRISEOPS_EVIDENCE_SUMMARIES") == "1")
    command = [*cli, mode, "--run-id", str(run.scope.run_id), "--action-id", str(run.action_id)]
    if supervisor_url:
        caller = {k: v for k, v in graph_env.items() if not k.startswith("ENTERPRISEOPS_")}
        caller.update(ENTERPRISEOPS_SUPERVISOR_URL=supervisor_url, ENTERPRISEOPS_REVIEW_TOKEN=token)
        command[1] = str(Path(cli[1]).with_name("observe.py"))
        return [*command, "--operation-id", str(uuid4())], caller
    if supervisor_python:
        program = Path(cli[1]).parents[1] / "supervisor" / "supervisor.py"
        transport = ["--specialist-url", specialist[0]] if specialist else ["--runtime-python", cli[0]]
        command = [str(supervisor_python), str(program), *command[2:], *transport,
                   "--operation-id", str(uuid4())]
    session_env = graph_env | {"ENTERPRISEOPS_REVIEW_TOKEN": token}

    if specialist:
        session_env.pop("ENTERPRISEOPS_INCIDENT_CHECKPOINT_DSN")
        session_env["ENTERPRISEOPS_SPECIALIST_KEY"] = specialist[1]
    return command, session_env


@contextmanager
def watch_runs(python, runtime_script, origin, dsn, runs, supervisor_python=None, *, fixture_summary=False, fixture_tool=False):
    cli, env = initialize(python, runtime_script, origin, dsn)
    if fixture_tool:
        env["ENTERPRISEOPS_INCIDENT_TOOL_CHOICE"] = "1"
    if fixture_summary:
        env["ENTERPRISEOPS_EVIDENCE_SUMMARIES"] = "1"
    with ExitStack() as stack:
        specialist = stack.enter_context(specialist_service(cli, env)) if supervisor_python else None
        supervisor = stack.enter_context(supervisor_service(supervisor_python, origin, specialist)) if specialist else None
        for run in runs:
            command, session_env = run_command(cli, env, run, dsn, "watch", supervisor_url=supervisor)
            process = stack.enter_context(subprocess.Popen(command, env=session_env))
            stack.callback(process.terminate)
        yield
