"""Initialize the disposable Cloud SQL database and one assigned investigation."""

from hashlib import sha256
import json
import os
import re
from uuid import uuid4
from pathlib import Path
import sys

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from enterpriseops_api.db_preflight import main as check_runtime_logins
from enterpriseops_api.simulation.simulator import record_rollback_proposal

from .__main__ import API, SCENARIOS, provision_scenario


def initialize(
    admin_dsn: str, approvals_dsn: str, issuer_dsn: str, host: str, issuer: str, subject: str, *, gate=None,
) -> bool:
    if not issuer.startswith("https://") or not subject.strip():
        raise ValueError("A reviewer identity is required.")

    passwords = {}
    for user, dsn in ((None, admin_dsn), ("demo_review", approvals_dsn), ("demo_identity", issuer_dsn)):
        parameters = conninfo_to_dict(dsn)
        if (
            not host or parameters.get("host") != host or parameters.get("dbname") != "enterpriseops"
            or parameters.get("port", "5432") != "5432" or "hostaddr" in parameters or "service" in parameters
        ):
            raise ValueError("All logins must point to the dedicated rehearsal database.")
        if user is None:
            continue
        if parameters.get("user") != user or len(parameters.get("password", "")) < 24:
            raise ValueError("Use the prescribed runtime logins and fresh passwords.")
        passwords[user] = parameters["password"]

    with psycopg.connect(admin_dsn, connect_timeout=5) as admin:
        admin.execute("SET LOCAL statement_timeout = '30s'")
        admin.execute("SELECT pg_advisory_xact_lock(hashtext('enterpriseops cloud rehearsal'))")
        if admin.execute("SELECT to_regnamespace('enterpriseops_workflow') IS NOT NULL").fetchone()[0]:
            return False

        for user, password in passwords.items():
            admin.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(user), sql.Literal(password)))
        admin.execute("CREATE ROLE demo_proposer NOLOGIN; CREATE ROLE demo_worker NOLOGIN")

        migrations = sorted((API / "migrations").glob("*.sql"))
        if not migrations:
            raise ValueError("The rehearsal image is missing migrations.")
        for path in migrations:
            migration = path.read_text(encoding="utf-8").strip()
            if not migration.startswith("BEGIN;") or not migration.endswith("COMMIT;"):
                raise ValueError("Expected a transaction-wrapped migration.")
            admin.execute(migration.removeprefix("BEGIN;").removesuffix("COMMIT;"))

        admin.execute(Path(__file__).with_name("grants.sql").read_text(encoding="utf-8"))
        if gate is None:
            run, proposer, proposal = provision_scenario(admin, SCENARIOS[0], reviewer_identity=(issuer, subject))
            with admin.cursor() as cursor:
                record_rollback_proposal(cursor, run.scope, proposer, proposal)
        else:
            for role, field in (("ck_owner", "owner_password"), ("ck_writer", "writer_password")):
                if len(gate[field]) < 24:
                    raise ValueError("Fresh checkpoint logins are required.")
                admin.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(role), sql.Literal(gate[field])))
            admin.execute("GRANT ck_owner TO CURRENT_USER")
            admin.execute("ALTER DATABASE incident_checkpoints OWNER TO ck_owner")
            manifest = seed_gate(admin, gate, issuer, subject)
    if gate is not None:
        print(json.dumps({"gate_cases": manifest}), flush=True)
    return True


def seed_gate(admin, gate, issuer, subject):
    limit = gate.get("decision_limit", 1)
    if type(limit) is not int or not 1 <= limit <= 5:
        raise ValueError("Allow between one and five decisions per incident.")
    if len(gate["worker_password"]) < 24 or not re.fullmatch(
        r"projects/[a-z][a-z0-9-]+/locations/global/publishers/google/models/gemini-[a-z0-9.-]+", gate["target"]
    ):
        raise ValueError("Invalid hosted incident configuration.")
    admin.execute(sql.SQL("ALTER ROLE demo_worker LOGIN PASSWORD {}").format(sql.Literal(gate["worker_password"])))
    if len({gate["cases"][s.tenant]["token"] for s in SCENARIOS}) != len(SCENARIOS):
        raise ValueError("Each rehearsal run requires a distinct session.")
    manifest = []
    for scenario in SCENARIOS:
        case = gate["cases"][scenario.tenant]
        if not re.fullmatch(r"runbook-sha256/[a-f0-9]{64}", case["pin"]) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", case["token"]):
            raise ValueError("Supply the pinned object and fresh scoped observation token.")
        run, proposer, proposal = provision_scenario(admin, scenario, reviewer_identity=(issuer, subject), runbook_pin=case["pin"])
        principal = uuid4()
        with admin.cursor() as cursor:
            fingerprint = record_rollback_proposal(cursor, run.scope, proposer, proposal)
            cursor.execute("""INSERT INTO enterpriseops_workflow.incident_supervisors
                (tenant_id, environment, run_id, principal_id) VALUES (%s,%s,%s,%s)""", (*run.scope.key, principal))
            cursor.execute("""INSERT INTO enterpriseops_workflow.approval_run_sessions
                (tenant_id,environment,run_id,principal_id,token_digest,expires_at)
                VALUES (%s,%s,%s,%s,%s,clock_timestamp()+interval '90 minutes')""",
                (*run.scope.key, principal, sha256(case["token"].encode()).digest()))
            cursor.execute("""INSERT INTO enterpriseops_workflow.evidence_summary_calls
                (tenant_id,environment,run_id,action_id,fingerprint,principal_id,provider,target,purpose,decision_step,decision_limit)
                SELECT %s,%s,%s,%s,%s,%s,'vertex',%s,'tool_choice',step,%s FROM generate_series(1,%s) AS step""",
                (*run.scope.key, run.action_id, fingerprint, principal, gate["target"], limit, limit))
        manifest.append({"tenant": scenario.tenant, "run_id": str(run.scope.run_id), "action_id": str(run.action_id),
                         "executor": str(run.executor), "verifier": str(run.verifier), "operation": str(uuid4())})
    return manifest


def main() -> int:
    try:
        created = initialize(
            os.environ["ENTERPRISEOPS_DATABASE_ADMIN_DSN"],
            os.environ["ENTERPRISEOPS_APPROVALS_DSN"],
            os.environ["ENTERPRISEOPS_SESSION_ISSUER_DSN"],
            os.environ["ENTERPRISEOPS_REHEARSAL_DATABASE_HOST"],
            os.environ["ENTERPRISEOPS_OIDC_ISSUER"],
            os.environ["ENTERPRISEOPS_REHEARSAL_REVIEWER_SUBJECT"],
            gate=json.loads(os.environ["ENTERPRISEOPS_GATE_SEED"]) if "ENTERPRISEOPS_GATE_SEED" in os.environ else None,
        )
    except (psycopg.Error, KeyError, OSError, ValueError):
        print("Rehearsal database initialization failed. Check the private login settings and database state.", file=sys.stderr)
        return 1
    print("Initialized assigned investigations." if created else "Found an existing workflow schema. Checking runtime logins.")
    return check_runtime_logins()


if __name__ == "__main__":
    sys.exit(main())
