"""Profile one operator-assigned SQL Server table using read-only aggregate queries."""
import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Annotated
from uuid import UUID

import psycopg
from pydantic import BaseModel, ConfigDict, Field, model_validator

from enterpriseops_api.integrations.bigquery_readiness import KeyCounts
from enterpriseops_api.readiness.readiness_stages import digest, finish_profile, record_profile


Identifier = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")]


class Table(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    database: Identifier
    owner: Identifier
    name: Identifier


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    tenant: str = Field(pattern=r"^[a-z0-9-]{1,64}$")
    environment: str = Field(pattern=r"^[a-z0-9-]{1,64}$")
    table: Table
    tenant_column: Identifier
    environment_column: Identifier
    key_column: Identifier
    timestamp_column: Identifier
    max_age_minutes: int = Field(strict=True, ge=1, le=43200)

    @model_validator(mode="after")
    def distinct_columns(self):
        if len({c.casefold() for c in self.columns}) != 4:
            raise ValueError("Each logical field needs its own column.")
        return self

    @property
    def columns(self):
        return (self.tenant_column, self.environment_column, self.key_column, self.timestamp_column)


def schema(cursor, table):
    cursor.execute("""SELECT c.name, TYPE_NAME(c.system_type_id), c.is_nullable
        FROM sys.columns AS c JOIN sys.tables AS t ON t.object_id=c.object_id
        JOIN sys.schemas AS s ON s.schema_id=t.schema_id
        WHERE DB_NAME()=? AND s.name=? AND t.name=? ORDER BY c.column_id""",
        (table.database, table.owner, table.name))
    columns = {name: (kind.lower(), bool(nullable)) for name, kind, nullable in cursor.fetchall()}
    if not columns:
        raise ValueError("Configured table unavailable.")
    return columns


def profile(cursor, contract, *, checked_at):
    table = contract.table
    columns = schema(cursor, table)
    checks = []
    compatible = True
    for logical, name in zip(("tenant", "environment", "key", "event_time"), contract.columns, strict=True):
        types = ("datetime2",) if logical == "event_time" else ("varchar", "nvarchar")
        kind, nullable = columns.get(name, (None, True))
        compatible &= kind in types
        passed = kind in types and not nullable
        expected = " or ".join(types) + " NOT NULL"
        checks.append({"check": f"{logical} ({name})", "expected": expected,
                       "observed": kind + (" NULL" if nullable else " NOT NULL") if kind else None,
                       "passed": passed, "remediation": None if passed else f"Map {name} to {expected}."})
    latest, counts = None, None
    freshness = quality = "incompatible"
    if compatible:
        # Only contract-validated identifiers enter SQL. Scope values and window bounds are parameters.
        tenant, environment, key, stamp = (f"[{c}]" for c in contract.columns)
        cutoff = checked_at - timedelta(minutes=2 * contract.max_age_minutes)
        cursor.execute(f"""WITH recent AS (
            SELECT {stamp} AS observed, NULLIF(LTRIM(RTRIM({key})), '') AS record_key
            FROM [{table.owner}].[{table.name}]
            WHERE {tenant} COLLATE Latin1_General_100_BIN2 = ? AND DATALENGTH(CONVERT(nvarchar(max), {tenant})) = ?
              AND {environment} COLLATE Latin1_General_100_BIN2 = ? AND DATALENGTH(CONVERT(nvarchar(max), {environment})) = ?
              AND {stamp} >= ?
        )
        SELECT MAX(observed), COUNT_BIG(*), COUNT_BIG(*) - COUNT_BIG(record_key),
               COUNT_BIG(record_key) - COUNT_BIG(DISTINCT record_key) FROM recent""",
            (contract.tenant, 2 * len(contract.tenant), contract.environment, 2 * len(contract.environment),
             cutoff.replace(tzinfo=None)))
        latest, rows, missing, duplicates = cursor.fetchone()
        if schema(cursor, table) != columns:
            raise ValueError("Schema changed during collection.")
        counts = KeyCounts(rows=rows, missing=missing, duplicates=duplicates)
        quality = "empty_window"
        if rows:
            quality = "defects" if missing or duplicates else "passed"
        freshness = "no_recent_rows"
        if latest is not None:
            latest = latest.replace(tzinfo=timezone.utc)
            age = checked_at - latest
            if age < timedelta(0):
                freshness = "future"
            elif age > timedelta(minutes=contract.max_age_minutes):
                freshness = "stale"
            else:
                freshness = "current"
    return {"tenant": contract.tenant, "environment": contract.environment, "source": "sqlserver",
            "table": table.model_dump(), "etag": digest(columns), "observed_at": checked_at.isoformat(),
            "schema_ready": all(c["passed"] for c in checks), "checks": checks,
            "freshness": {"status": freshness, "column": contract.timestamp_column,
                          "max_age_minutes": contract.max_age_minutes, "checked_at": checked_at.isoformat() if compatible else None,
                          "latest_at": latest.isoformat() if latest else None},
            "key_quality": {"status": quality, "column": contract.key_column,
                            "counts": counts.model_dump() if counts else None}}


def collect(contract):
    import pyodbc

    def quoted(name):
        value = os.environ["ENTERPRISEOPS_SQLSERVER_" + name]
        if not value or "\x00" in value:
            raise ValueError("Invalid SQL Server connection setting.")
        return "{" + value.replace("}", "}}") + "}"

    host = os.environ["ENTERPRISEOPS_SQLSERVER_HOST"]
    if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host):
        raise ValueError("Configure a SQL Server hostname.")
    connection_string = (
        f"DRIVER={{ODBC Driver 18 for SQL Server}};SERVER=tcp:{host},1433;DATABASE={contract.table.database};"
        f"UID={quoted('USER')};PWD={quoted('PASSWORD')};Encrypt=yes;TrustServerCertificate=no;"
        "ApplicationIntent=ReadOnly;ConnectRetryCount=0"
    )
    try:
        with closing(pyodbc.connect(connection_string, timeout=5, autocommit=True, readonly=True)) as connection:
            connection.timeout = 10
            with closing(connection.cursor()) as cursor:
                table = f"[{contract.table.owner}].[{contract.table.name}]"
                cursor.execute("""SELECT permission_name FROM fn_my_permissions(?, 'OBJECT')
                                  WHERE permission_name IN ('INSERT','UPDATE','DELETE','ALTER','CONTROL')""", (table,))
                if cursor.fetchone() is not None:
                    raise ValueError("The configured login has write permissions.")
                return profile(cursor, contract, checked_at=datetime.now(timezone.utc))
    except pyodbc.Error:
        raise ValueError("SQL Server profile unavailable.") from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("contract", type=Path)
    parser.add_argument("--save-for", nargs=3, type=UUID, metavar=("RUN_ID", "ACTION_ID", "ASSESSMENT_ID"))
    stage = parser.add_mutually_exclusive_group()
    stage.add_argument("--resume", action="store_true")
    stage.add_argument("--profile-only", action="store_true")
    parser.add_argument("--reviewer-python", type=Path)
    args = parser.parse_args()
    if not args.save_for and (args.resume or args.profile_only or args.reviewer_python):
        parser.error("Saved stages require --save-for.")
    if args.profile_only and args.reviewer_python:
        parser.error("Select the reviewer when finishing the assessment.")
    try:
        contract = Contract.model_validate_json(args.contract.read_bytes())
        if not args.resume:
            report = collect(contract)
        if args.save_for:
            with psycopg.connect(os.environ["ENTERPRISEOPS_READINESS_DSN"], connect_timeout=5) as writer:
                if not args.resume:
                    record_profile(writer, contract, *args.save_for, report)
                if args.profile_only:
                    print(json.dumps({"stage": "profiled", "assessment_id": str(args.save_for[2])}))
                    return 0
                report = finish_profile(writer, contract, *args.save_for, args.reviewer_python)
    except (ImportError, ValueError, KeyError, OSError, psycopg.Error, subprocess.TimeoutExpired):
        parser.exit(2, "Could not complete SQL Server readiness. Check the contract, connection and assignment.\n")
    print(json.dumps(report, indent=2))
    return int(not report["schema_ready"] or report["freshness"]["status"] != "current" or report["key_quality"]["status"] != "passed")


if __name__ == "__main__":
    raise SystemExit(main())
