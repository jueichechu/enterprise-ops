"""Run the optional incident graph using only disposable demo credentials."""
from contextlib import contextmanager, ExitStack
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from secrets import token_urlsafe
from uuid import uuid4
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
        admin.execute("CREATE DATABASE incident_checkpoints OWNER demo_graph")
    graph_env = env | {"ENTERPRISEOPS_API_URL": origin, "ENTERPRISEOPS_INCIDENT_CHECKPOINT_DSN":
                       make_conninfo(dsn("demo_graph"), dbname="incident_checkpoints")}
    cli = [str(python), str(runtime_script)]
    subprocess.run([*cli, "setup"], env=graph_env, check=True, timeout=30)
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


def run_command(cli, graph_env, run, dsn, mode, supervisor_python=None):
    subject = run.scope.tenant_id + "-graph"
    with psycopg.connect(dsn("demo_admin")) as admin:
        admin.execute("""INSERT INTO enterpriseops_workflow.identity_run_memberships
                         (issuer, subject, tenant_id, environment, run_id, principal_id)
                         VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (issuer, subject, run_id) DO NOTHING""", (ISSUER, subject, *run.scope.key, uuid4()))
        if supervisor_python:
            admin.execute("""INSERT INTO enterpriseops_workflow.incident_supervisors
                SELECT tenant_id, environment, run_id, principal_id FROM enterpriseops_workflow.identity_run_memberships
                 WHERE issuer=%s AND subject=%s AND run_id=%s ON CONFLICT DO NOTHING""",
                          (ISSUER, subject, run.scope.run_id))
    token = session_token(run, dsn, subject)
    command = [*cli, mode, "--run-id", str(run.scope.run_id), "--action-id", str(run.action_id)]
    if supervisor_python:
        program = Path(cli[1]).parents[1] / "supervisor" / "supervisor.py"
        command = [str(supervisor_python), str(program), *command[2:], "--runtime-python", cli[0],
                   "--operation-id", str(uuid4())]
    session_env = graph_env | {"ENTERPRISEOPS_REVIEW_TOKEN": token}

    return command, session_env


@contextmanager
def watch_runs(python, runtime_script, origin, dsn, runs, supervisor_python=None):
    cli, env = initialize(python, runtime_script, origin, dsn)
    with ExitStack() as stack:
        for run in runs:
            command, session_env = run_command(cli, env, run, dsn, "watch", supervisor_python)
            process = stack.enter_context(subprocess.Popen(command, env=session_env))
            stack.callback(process.terminate)
        yield
