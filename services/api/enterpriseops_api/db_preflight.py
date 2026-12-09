"""Check the deployed API's PostgreSQL logins and role boundaries without writes."""

import os
import sys

import psycopg


PROBES = {
    "ENTERPRISEOPS_APPROVALS_DSN": """
        has_table_privilege(to_regclass('enterpriseops_workflow.rollback_decisions'), 'INSERT')
        AND has_function_privilege(to_regprocedure(
            'enterpriseops_workflow.resolve_approval_session(bytea,uuid)'), 'EXECUTE')
        AND NOT has_any_column_privilege(to_regclass('enterpriseops_workflow.rollback_proposals'), 'UPDATE')
    """,
    "ENTERPRISEOPS_SESSION_ISSUER_DSN": """
        has_function_privilege(to_regprocedure(
            'enterpriseops_workflow.issue_identity_review_session(text,text,uuid,bytea,timestamptz)'), 'EXECUTE')
        AND has_function_privilege(to_regprocedure(
            'enterpriseops_workflow.open_assigned_investigation(bytea,uuid,uuid,bytea)'), 'EXECUTE')
        AND NOT has_any_column_privilege(to_regclass('enterpriseops_workflow.rollback_decisions'), 'INSERT')
    """,
    "ENTERPRISEOPS_PROPOSALS_DSN": """
        has_function_privilege(to_regprocedure(
            'enterpriseops_workflow.lock_replacement_target(uuid)'), 'EXECUTE')
        AND has_column_privilege(to_regclass('enterpriseops_workflow.rollback_proposals'), 'proposal', 'UPDATE')
        AND NOT has_any_column_privilege(to_regclass('enterpriseops_workflow.rollback_decisions'), 'INSERT')
    """,
}


def inspect_login(dsn: str, probe: str):
    with psycopg.connect(dsn, connect_timeout=5) as connection:
        connection.read_only = True
        connection.execute("SET LOCAL statement_timeout = '5s'")
        connection.execute("SET LOCAL search_path = pg_catalog")
        return connection.execute(f"""
            SELECT session_user, current_database(), inet_server_addr(), inet_server_port(),
                   to_regprocedure('enterpriseops_workflow.lock_replacement_target(uuid)') IS NOT NULL,
                   COALESCE(
                       session_user = current_user
                       AND has_schema_privilege(to_regnamespace('enterpriseops_workflow'), 'USAGE')
                       AND NOT has_any_column_privilege(
                           to_regclass('enterpriseops_workflow.simulator_deployments'), 'INSERT, UPDATE')
                       AND NOT has_table_privilege(
                           to_regclass('enterpriseops_workflow.simulator_deployments'), 'DELETE, TRUNCATE')
                       AND ({probe}), false)
        """).fetchone()


def main() -> int:
    logins = set()
    databases = set()
    rejected = False
    for setting, probe in PROBES.items():
        dsn = os.environ.get(setting)
        if not dsn:
            if setting != "ENTERPRISEOPS_PROPOSALS_DSN":
                print(f"BLOCKED {setting} is missing")
                rejected = True
            continue
        try:
            login, database, address, port, migrated, scoped = inspect_login(dsn, probe)
        except (psycopg.Error, ValueError):
            print(f"BLOCKED {setting} could not complete the database probe")
            rejected = True
            continue
        if not migrated or not scoped:
            reason = "missing migration 0009 schema marker" if not migrated else "unexpected effective privileges"
            print(f"BLOCKED {setting} ({reason})")
            rejected = True
        elif login in logins:
            print(f"BLOCKED {setting} reuses another runtime login")
            rejected = True
        else:
            print(f"OK {setting}")
        logins.add(login)
        databases.add((database, address, port))

    if len(databases) > 1:
        print("BLOCKED Runtime logins connected to different database endpoints")
        rejected = True
    return int(rejected)


if __name__ == "__main__":
    sys.exit(main())
