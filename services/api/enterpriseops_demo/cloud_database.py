"""Initialize the disposable Cloud SQL database and one assigned investigation."""

import os
from pathlib import Path
import sys

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from enterpriseops_api.db_preflight import main as check_runtime_logins
from enterpriseops_api.simulator import record_rollback_proposal

from .__main__ import API, SCENARIOS, provision_scenario


def initialize(
    admin_dsn: str, approvals_dsn: str, issuer_dsn: str, host: str, issuer: str, subject: str,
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
        run, proposer, proposal = provision_scenario(admin, SCENARIOS[0], reviewer_identity=(issuer, subject))
        with admin.cursor() as cursor:
            record_rollback_proposal(cursor, run.scope, proposer, proposal)
    return True


def main() -> int:
    try:
        created = initialize(
            os.environ["ENTERPRISEOPS_DATABASE_ADMIN_DSN"],
            os.environ["ENTERPRISEOPS_APPROVALS_DSN"],
            os.environ["ENTERPRISEOPS_SESSION_ISSUER_DSN"],
            os.environ["ENTERPRISEOPS_REHEARSAL_DATABASE_HOST"],
            os.environ["ENTERPRISEOPS_OIDC_ISSUER"],
            os.environ["ENTERPRISEOPS_REHEARSAL_REVIEWER_SUBJECT"],
        )
    except (psycopg.Error, KeyError, OSError, ValueError):
        print("Rehearsal database initialization failed. Check the private login settings and database state.", file=sys.stderr)
        return 1
    print("Initialized one assigned investigation." if created else "Found an existing workflow schema. Checking runtime logins.")
    return check_runtime_logins()


if __name__ == "__main__":
    sys.exit(main())
