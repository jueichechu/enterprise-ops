"""Start a disposable local dashboard with two assigned synthetic investigations."""

import argparse
from contextlib import closing, contextmanager, ExitStack, nullcontext, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from shlex import quote
from shutil import which
import signal
import socket
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic
from urllib.request import build_opener, ProxyHandler
from uuid import UUID, uuid4

import psycopg
import requests
from psycopg.conninfo import make_conninfo

from enterpriseops_demo.runbooks import demo_policy
from enterpriseops_api.incidents.runbook_policy import runbook_reference
from enterpriseops_api.retrieval.embeddings import SentenceEncoder
from enterpriseops_api.simulation.deployments import deployment_record_id
from enterpriseops_api.simulation.seed import seed
from enterpriseops_api.simulation.simulator import RollbackProposal, publish_rollback
from enterpriseops_api.integrations.bigquery_readiness import Contract, Metadata, assess
from enterpriseops_api.readiness.readiness_stages import finish_profile, record_profile
from enterpriseops_api.workflows.workflow_intake import RunScope, bind_run_scope, scoped_transaction
from enterpriseops_api.workflows.workflow_worker import process_delivery

from .retrieval import index_sources
from .identity import CLIENT_ID, ISSUER, provider

API = Path(__file__).resolve().parents[2]
WEB = API.parent.parent / "apps/web"
NEXT = WEB / "node_modules/next/dist/bin/next"


@dataclass(frozen=True)
class Scenario:
    tenant: str
    customer: str
    incident: str
    service: str
    current_release: str
    previous_release: str


CONTOSO = Scenario("contoso-retail", "Contoso Retail", "INC-2031", "retail-checkout", "v3.4.2", "v3.4.1")
SCENARIOS = (
    Scenario("northstar-commerce", "Northstar Commerce", "INC-1042", "checkout-api", "v2.8.1", "v2.8.0"),
    CONTOSO,
)


@dataclass(frozen=True)
class DemoRun:
    scope: RunScope
    action_id: UUID
    executor: UUID
    verifier: UUID


@contextmanager
def temporary_database(directory: Path):
    data = directory / "pg"
    sockets = directory / "socket"
    sockets.mkdir(mode=0o700)
    subprocess.run(
        ["initdb", "-D", data, "-U", "demo_admin", "--auth-local=trust", "--auth-host=reject",
         "--no-locale", "--encoding=UTF8"], check=True, stdout=subprocess.DEVNULL, timeout=30,
    )
    try:
        options = f"-h '' -k {quote(str(sockets))} -c unix_socket_permissions=0700"
        subprocess.run(
            ["pg_ctl", "-D", data, "-l", directory / "postgres.log", "-o", options, "-w", "-t", "10", "start"],
            check=True, stdout=subprocess.DEVNULL, timeout=15,
        )
        yield lambda user: make_conninfo(host=str(sockets), dbname="postgres", user=user,
                                          connect_timeout=3, options="-c statement_timeout=5000")
    finally:
        if (data / "postmaster.pid").exists():
            subprocess.run(
                ["pg_ctl", "-D", data, "-m", "fast", "-w", "-t", "10", "stop"],
                check=True, stdout=subprocess.DEVNULL, timeout=15,
            )


def provision(dsn, reviewer_python=None, *, pending_reviews=None, encoder=None) -> list[DemoRun]:
    with psycopg.connect(dsn("demo_admin"), autocommit=True) as admin:
        if encoder:
            admin.execute("CREATE EXTENSION vector WITH SCHEMA public")
        admin.execute("""
            CREATE ROLE demo_migration NOLOGIN;
            CREATE ROLE demo_proposer LOGIN;
            CREATE ROLE demo_review LOGIN;
            CREATE ROLE demo_identity LOGIN;
            CREATE ROLE demo_readiness LOGIN;
            CREATE ROLE demo_search_writer LOGIN;
            CREATE ROLE demo_worker LOGIN;
            GRANT CREATE ON DATABASE postgres TO demo_migration;
            SET ROLE demo_migration;
        """)
        for migration in sorted((API / "migrations").glob("*.sql")):
            admin.execute(migration.read_text())
        admin.execute(Path(__file__).with_name("grants.sql").read_text())
        admin.execute("GRANT USAGE ON SCHEMA enterpriseops_workflow TO demo_readiness")
        admin.execute("GRANT SELECT, INSERT ON enterpriseops_workflow.readiness_profiles, enterpriseops_workflow.readiness_reports TO demo_readiness")
        admin.execute("GRANT USAGE ON SCHEMA enterpriseops_workflow TO demo_search_writer")
        admin.execute("GRANT SELECT, INSERT, DELETE ON enterpriseops_workflow.investigation_sources TO demo_search_writer")
        admin.execute("GRANT SELECT, INSERT, UPDATE ON enterpriseops_workflow.source_refreshes TO demo_search_writer")
        if encoder:
            admin.execute((API / "optional/investigation_vectors.sql").read_text())
            admin.execute("GRANT SELECT ON enterpriseops_workflow.investigation_vectors TO demo_review")
            admin.execute("GRANT INSERT ON enterpriseops_workflow.investigation_vectors TO demo_search_writer")
        admin.execute("RESET ROLE")
        with admin.transaction():
            runs = [provision_scenario(admin, scenario) for scenario in SCENARIOS]
        # Publish after the fixture rows are committed so the restricted role can see its grant.
        with psycopg.connect(dsn("demo_proposer")) as proposals:
            for run, proposer, proposal in runs:
                publish_rollback(proposals, run.scope, proposer, proposal)
    examples = API / "examples" / "readiness"
    for run, _, _ in runs:
        with psycopg.connect(dsn("demo_search_writer")) as indexer:
            index_sources(indexer, run, encoder)
        fixture = {"northstar-commerce": "northstar", "contoso-retail": "contoso"}[run.scope.tenant_id]
        contract = Contract.model_validate_json((examples / f"{fixture}.contract.json").read_bytes())
        history = sorted(examples.glob(f"{fixture}.*.metadata.json"))
        history.append(examples / f"{fixture}.metadata.json")
        with psycopg.connect(dsn("demo_readiness")) as writer:
            for snapshot in history:
                metadata = Metadata.model_validate_json(snapshot.read_bytes())
                report = assess(contract, metadata, source="synthetic")
                assignment = (run.scope.run_id, run.action_id, uuid4())
                record_profile(writer, contract, *assignment, report)
                if pending_reviews is None:
                    finish_profile(writer, contract, *assignment, reviewer_python)
                else:
                    pending_reviews.append((run, assignment[2]))
    return [run for run, _, _ in runs]


def assign_readiness(dsn, run, assessment_id):
    from .incident_graph import session_token

    subject = run.scope.tenant_id + "-readiness"
    with psycopg.connect(dsn("demo_admin")) as admin:
        admin.execute("""INSERT INTO enterpriseops_workflow.identity_run_memberships
            (issuer, subject, tenant_id, environment, run_id, principal_id) VALUES (%s,%s,%s,%s,%s,%s)
            ON CONFLICT (issuer,subject,run_id) DO NOTHING""", (ISSUER, subject, *run.scope.key, uuid4()))
        admin.execute("""INSERT INTO enterpriseops_workflow.readiness_reviewers
            (tenant_id,environment,run_id,action_id,assessment_id,principal_id)
            SELECT tenant_id, environment, run_id, %s, %s, principal_id
            FROM enterpriseops_workflow.identity_run_memberships
            WHERE issuer=%s AND subject=%s AND run_id=%s ON CONFLICT DO NOTHING""",
            (run.action_id, assessment_id, ISSUER, subject, run.scope.run_id))
    return session_token(run, dsn, subject)


def provision_scenario(
    admin, scenario: Scenario, *, reviewer_identity: tuple[str, str] | None = None, runbook_pin: str | None = None,
) -> tuple[DemoRun, UUID, RollbackProposal]:
    scope = RunScope(scenario.tenant, "demo", uuid4())
    proposer, reviewer, executor, verifier = (uuid4() for _ in range(4))
    runbook_refs = (runbook_pin,) if runbook_pin else ()
    if reviewer_identity is None and not runbook_refs:
        policy = demo_policy()
        source = policy.sources[(scope.tenant_id, scope.environment, scenario.incident)]
        runbook_refs = (runbook_reference(policy.reader(source)),)
    proposal = RollbackProposal(
        action_id=uuid4(), version=1, operation_id=uuid4(), service_id=scenario.service,
        expected_revision=1, expected_release=scenario.current_release, rollback_release=scenario.previous_release,
        evidence_refs=(f"deployment-{scenario.incident}",
                       deployment_record_id(scenario.tenant, scenario.service, scenario.current_release), *runbook_refs),
        expires_at=datetime.now(timezone.utc) + timedelta(hours=8),
    )
    bind_run_scope(admin, scope)
    admin.execute(
        """INSERT INTO enterpriseops_workflow.simulator_deployments
                  (tenant_id, environment, run_id, service_id, release, rollback_release,
                   revision, healthy, rollback_healthy)
           VALUES (%s, %s, %s, %s, %s, %s, 1, false, true)""",
        (*scope.key, scenario.service, scenario.current_release, scenario.previous_release),
    )
    with admin.cursor() as cursor:
        cursor.executemany(
            """INSERT INTO enterpriseops_workflow.simulator_permissions
                      (tenant_id, environment, run_id, principal_id, permission)
               VALUES (%s, %s, %s, %s, %s)""",
            [(*scope.key, principal, permission) for principal, permission in (
                (proposer, "propose"), (reviewer, "approve"), (executor, "execute"), (verifier, "verify"),
            )],
        )
        memberships = [(ISSUER, scenario.tenant, reviewer), (ISSUER, scenario.tenant + "-proposer", proposer)]
        if reviewer_identity is not None:
            memberships = [(*reviewer_identity, reviewer)]
        cursor.executemany(
            """INSERT INTO enterpriseops_workflow.identity_run_memberships
                      (issuer, subject, tenant_id, environment, run_id, principal_id)
               VALUES (%s, %s, %s, %s, %s, %s)""",
            [(issuer, subject, *scope.key, principal) for issuer, subject, principal in memberships],
        )
    return DemoRun(scope, proposal.action_id, executor, verifier), proposer, proposal


@contextmanager
def temporary_contoso_ledger_mismatch(evidence: Path):
    key = (CONTOSO.tenant, CONTOSO.incident)
    with closing(sqlite3.connect(evidence.resolve().as_uri() + "?mode=rw", uri=True)) as ledger:
        original = ledger.execute("SELECT payload FROM deployments WHERE customer_id = ? AND incident_id = ?", key).fetchone()
        if original is None:
            raise RuntimeError("The Contoso demo ledger record is missing.")
        with ledger:
            ledger.execute(
                """UPDATE deployments SET payload = json_set(payload, '$.detail.previousRelease', ?)
                    WHERE customer_id = ? AND incident_id = ?""",
                (CONTOSO.previous_release + "-demo-mismatch", *key),
            )
        try:
            yield
        finally:
            with ledger:
                ledger.execute("UPDATE deployments SET payload = ? WHERE customer_id = ? AND incident_id = ?",
                               (original[0], *key))


def run_pending_rollbacks(worker, runs: list[DemoRun], evidence: Path, *, demonstrate_evidence_block: bool = False, changed_runbook: bool = False, runbook_policy=None) -> None:
    for run in runs:
        with scoped_transaction(worker, run.scope):
            queued = worker.execute(
                """SELECT task.task_id, proposal.version
                     FROM enterpriseops_workflow.accepted_tasks AS task
                     JOIN enterpriseops_workflow.dispatch_outbox AS delivery
                       USING (tenant_id, environment, run_id, task_id)
                     JOIN enterpriseops_workflow.rollback_proposals AS proposal
                       USING (tenant_id, environment, run_id)
                    WHERE (proposal.tenant_id, proposal.environment, proposal.run_id, proposal.action_id) = (%s, %s, %s, %s)
                      AND task.operation_id = (proposal.proposal->>'operation_id')::uuid
                      AND delivery.completed_at IS NULL AND task.request->>'kind' = 'execute_approved_rollback'""",
                (*run.scope.key, run.action_id),
            ).fetchone()
        if queued is None:
            continue
        task_id, version = queued
        demonstrate = demonstrate_evidence_block and run.scope.tenant_id == CONTOSO.tenant and version == 1
        with temporary_contoso_ledger_mismatch(evidence) if demonstrate else nullcontext():
            result = process_delivery(worker, run.scope, task_id, evidence,
                                      rollback_executor=run.executor, rollback_verifier=run.verifier, runbooks=runbook_policy or demo_policy(changed_runbook))
        if demonstrate and result is not None and result.result.get("reason_code") == "release_evidence_mismatch":
            print("Contoso rollback blocked and its demo ledger restored. Sign in as Contoso Retail proposer to publish a replacement.",
                  flush=True)


def free_port(requested: int = 0) -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", requested))
        return listener.getsockname()[1]


@contextmanager
def serve(command: list[str], cwd: Path, env: dict[str, str], ready_url: str, stop: Event):
    opener = build_opener(ProxyHandler({}))
    process = subprocess.Popen(command, cwd=cwd, env=env, start_new_session=True)
    try:
        deadline = monotonic() + 30
        while process.poll() is None and monotonic() < deadline and not stop.is_set():
            try:
                with opener.open(ready_url, timeout=2) as response:
                    if response.status == 200:
                        break
            except OSError:
                stop.wait(0.2)
        else:
            raise RuntimeError(f"Local service did not start at {ready_url}.")
        yield process
    finally:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0, help="dashboard port (default: choose an available port)")
    parser.add_argument("--scenario", choices=("standard", "release-evidence-block", "changed-runbook"), default="standard",
                        help="demonstrate a release ledger mismatch before Contoso's first rollback")
    parser.add_argument("--incident-runtime-python", type=Path, help="Python from the optional incident runtime environment")
    fixtures = parser.add_mutually_exclusive_group()
    fixtures.add_argument("--fixture-tool-choice", action="store_true", help="Exercise bounded tool selection with a synthetic provider")
    fixtures.add_argument("--fixture-summaries", action="store_true", help="Attach a synthetic release summary and usage receipt to incident traces")
    parser.add_argument("--embedding-dir", type=Path, help="Enable pgvector search with pinned local model files")
    parser.add_argument("--readiness-python", type=Path, help="Run the bounded readiness reviewer in its CrewAI environment")
    parser.add_argument("--supervisor-python", type=Path, help="Delegate configured incident and readiness work through the supervisor")
    args = parser.parse_args()
    if (args.fixture_summaries or args.fixture_tool_choice) and not args.incident_runtime_python:
        parser.error("Incident provider fixtures require --incident-runtime-python")
    if args.supervisor_python and not (args.incident_runtime_python or args.readiness_python):
        parser.error("--supervisor-python requires --incident-runtime-python or --readiness-python")
    if os.name != "posix" or os.geteuid() == 0 or not all(which(command) for command in ("initdb", "pg_ctl", "node")):
        parser.error("Use a non-root Unix account with PostgreSQL server tools and Node.js on PATH.")
    if not NEXT.is_file() or not (WEB / ".next/BUILD_ID").is_file():
        parser.error("Install and build apps/web before starting the demo.")
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535.")
    for name in tuple(os.environ):
        if name.startswith(("PG", "ENTERPRISEOPS_")) or name.lower().endswith("_proxy"):
            del os.environ[name]
    web_port = free_port(args.port)
    api_port = free_port()
    while api_port == web_port:
        api_port = free_port()
    origin, api_url = f"http://localhost:{web_port}", f"http://127.0.0.1:{api_port}"
    stop = Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())
    with TemporaryDirectory(prefix="enterpriseops-demo-", dir="/tmp") as temporary, ExitStack() as stack:
        directory = Path(temporary)
        dsn = stack.enter_context(temporary_database(directory))
        pending = [] if args.supervisor_python and args.readiness_python else None
        model_dir = args.embedding_dir.resolve() if args.embedding_dir else None
        runs = provision(dsn, args.readiness_python, pending_reviews=pending, encoder=SentenceEncoder(model_dir) if model_dir else None)
        identities = {subject: label for scenario in SCENARIOS for subject, label in (
            (scenario.tenant, scenario.customer), (scenario.tenant + "-proposer", scenario.customer + " proposer"),
        )}
        identity_url, client_secret = stack.enter_context(provider(origin + "/auth/review/callback", identities))
        evidence = directory / "evidence.sqlite3"
        seed(evidence)
        identity = {"ENTERPRISEOPS_OIDC_ISSUER": ISSUER, "ENTERPRISEOPS_OIDC_AUDIENCE": CLIENT_ID}
        api = stack.enter_context(serve(
            [sys.executable, "-m", "uvicorn", "enterpriseops_demo.runbooks:create_app", "--factory", "--host", "127.0.0.1", "--port",
             str(api_port), "--no-access-log"], API, os.environ | identity | {
                **({"ENTERPRISEOPS_EMBEDDING_DIR": str(model_dir)} if model_dir else {}),
                **({"ENTERPRISEOPS_SUMMARY_PROVIDER": "synthetic"} if args.fixture_summaries or args.fixture_tool_choice else {}),
                "ENTERPRISEOPS_DEMO_CHANGED_RUNBOOK": "1" if args.scenario == "changed-runbook" else "0",
                "ENTERPRISEOPS_EVIDENCE_DB": str(evidence), "ENTERPRISEOPS_APPROVALS_DSN": dsn("demo_review"),
                "ENTERPRISEOPS_PROPOSALS_DSN": dsn("demo_proposer"),
                "ENTERPRISEOPS_SESSION_ISSUER_DSN": dsn("demo_identity"), "ENTERPRISEOPS_OIDC_JWKS_URL": identity_url + "/keys",
            }, api_url + "/health", stop,
        ))
        if pending:
            from .incident_graph import supervisor_service
            with supervisor_service(args.supervisor_python, api_url, reviewer_python=args.readiness_python) as supervisor:
                for run, assessment_id in pending:
                    token = assign_readiness(dsn, run, assessment_id)
                    url = f"{supervisor}/runs/{run.scope.run_id}/actions/{run.action_id}/readiness/{assessment_id}"
                    with requests.post(url, headers={"Authorization": "Bearer " + token},
                                       allow_redirects=False, timeout=55) as reply:
                        reply.raise_for_status()
        web = stack.enter_context(serve(
            ["node", str(NEXT), "start", "--hostname", "127.0.0.1", "--port", str(web_port)],
            WEB, os.environ | identity | {
                **({"ENTERPRISEOPS_VECTOR_SEARCH": "1"} if model_dir else {}),
                "ENTERPRISEOPS_WEB_ORIGIN": origin, "ENTERPRISEOPS_API_URL": api_url,
                "ENTERPRISEOPS_OIDC_AUTHORIZATION_URL": identity_url + "/authorize",
                "ENTERPRISEOPS_OIDC_TOKEN_URL": identity_url + "/token", "ENTERPRISEOPS_OIDC_CLIENT_SECRET": client_secret,
                "NEXT_TELEMETRY_DISABLED": "1",
            }, f"http://127.0.0.1:{web_port}/incidents", stop,
        ))
        if args.incident_runtime_python:
            from .incident_graph import watch_runs
            stack.enter_context(watch_runs(args.incident_runtime_python.absolute(),
                API.parent / "incident" / "incident_runtime.py", api_url, dsn, runs, args.supervisor_python, fixture_summary=args.fixture_summaries,
                fixture_tool=args.fixture_tool_choice))
        worker = stack.enter_context(psycopg.connect(dsn("demo_worker")))
        print(f"Open {origin}/incidents and sign in as a fictional reviewer.", flush=True)
        demonstrate_evidence_block = args.scenario == "release-evidence-block"
        if demonstrate_evidence_block:
            print("Approve Contoso Retail's first rollback, then refresh its run activity to see the evidence block.", flush=True)
        print("Ctrl+C stops the demo and discards its local state.", flush=True)
        while not stop.wait(0.5):
            if api.poll() is not None or web.poll() is not None:
                raise RuntimeError("A demo server stopped unexpectedly.")
            run_pending_rollbacks(worker, runs, evidence, demonstrate_evidence_block=demonstrate_evidence_block,
                                  changed_runbook=args.scenario == "changed-runbook")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, psycopg.Error, sqlite3.Error, subprocess.SubprocessError) as error:
        sys.exit(f"Demo stopped: {error}")
