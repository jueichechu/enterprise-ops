"""Assess a configured BigQuery table against a customer's integration contract."""

import argparse
import json
import os
from uuid import UUID

import psycopg
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Literal

import google.auth
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from requests import RequestException, Session


Identifier = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,299}$")]
Text = Annotated[str, Field(min_length=1, max_length=1024)]
Mode = Literal["NULLABLE", "REQUIRED", "REPEATED"]
LIMIT = 256 * 1024


class TableRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    projectId: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")]
    datasetId: Identifier
    tableId: Identifier


class ColumnRequirement(BaseModel):
    model_config = ConfigDict(extra="forbid")

    column: Identifier
    type: Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_]+$")]
    mode: Mode


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tenant: Text
    environment: Text
    table: TableRef
    fields: Annotated[dict[Identifier, ColumnRequirement], Field(min_length=1, max_length=100)]
    partition_field: Identifier | None = None

    @model_validator(mode="after")
    def unique_mappings(self):
        columns = [field.column.casefold() for field in self.fields.values()]
        if len(set(columns)) != len(columns):
            raise ValueError("Map each logical field to a distinct source column.")
        return self


class Column(BaseModel):
    name: Text
    type: Text
    mode: Mode = "NULLABLE"


class Schema(BaseModel):
    fields: list[Column]


class TimePartitioning(BaseModel):
    field: Text | None = None


class Metadata(BaseModel):
    model_config = ConfigDict(populate_by_name=False)

    tableReference: TableRef
    etag: Text
    type: Text
    table_schema: Schema = Field(alias="schema")
    timePartitioning: TimePartitioning | None = None


def read_table(client: Session, table: TableRef) -> Metadata:
    url = f"https://bigquery.googleapis.com/bigquery/v2/projects/{table.projectId}/datasets/{table.datasetId}/tables/{table.tableId}"
    with client.get(
        url, params={"fields": "tableReference,etag,type,schema(fields(name,type,mode)),timePartitioning(field)"},
        allow_redirects=False, timeout=(3, 5), stream=True,
    ) as response:
        if response.status_code != 200:
            raise ValueError(f"Table metadata request failed with HTTP {response.status_code}.")
        body = bytearray()
        for chunk in response.iter_content(16384):
            if len(body) + len(chunk) > LIMIT:
                raise ValueError("Table metadata exceeded the response limit.")
            body.extend(chunk)
    metadata = Metadata.model_validate_json(body)
    if metadata.tableReference != table:
        raise ValueError("BigQuery returned a different table.")
    return metadata


def assess(contract: Contract, metadata: Metadata, *, source: Literal["live", "synthetic"]) -> dict:
    if metadata.tableReference != contract.table:
        raise ValueError("The evidence belongs to another table.")
    columns = {column.name.casefold(): column for column in metadata.table_schema.fields}
    if len(columns) != len(metadata.table_schema.fields):
        raise ValueError("Ambiguous source column names.")
    checks = []

    def check(name, expected, observed, remedy):
        passed = expected == observed
        checks.append({"check": name, "expected": expected, "observed": observed, "passed": passed,
                       "remediation": None if passed else remedy})

    check("table_kind", "TABLE", metadata.type, "Configure a physical table for this integration.")
    for logical, requirement in contract.fields.items():
        column = columns.get(requirement.column.casefold())
        expected = f"{requirement.type} {requirement.mode}"
        observed = f"{column.type} {column.mode}" if column else None
        check(f"{logical} ({requirement.column})", expected, observed,
              f"Provide {requirement.column} with the required type and mode, or correct the mapping.")
    if contract.partition_field:
        partition = metadata.timePartitioning.field if metadata.timePartitioning else None
        check("time_partition_column", contract.partition_field.casefold(), partition.casefold() if partition else None,
              "Check the table's time partition column before running historical queries.")
    return {
        "tenant": contract.tenant, "environment": contract.environment, "source": source,
        "observed_at": datetime.now(timezone.utc).isoformat(), "table": contract.table.model_dump(),
        "etag": metadata.etag, "schema_ready": all(item["passed"] for item in checks), "checks": checks,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("contract", type=Path, help="Trusted operator-selected JSON contract")
    parser.add_argument("--synthetic", type=Path, help="Use a synthetic table metadata fixture")
    parser.add_argument("--save-for", nargs=3, type=UUID, metavar=("RUN_ID", "ACTION_ID", "ASSESSMENT_ID"),
                        help="Save evidence to a provisioned investigation using ENTERPRISEOPS_READINESS_DSN")
    args = parser.parse_args()
    if args.save_for and not os.environ.get("ENTERPRISEOPS_READINESS_DSN"):
        parser.error("Configure the readiness writer database login before saving.")
    try:
        contract = Contract.model_validate_json(args.contract.read_bytes())
        if args.synthetic:
            metadata = Metadata.model_validate_json(args.synthetic.read_bytes())
        else:
            credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/bigquery.readonly"])
            with AuthorizedSession(credentials, max_refresh_attempts=0, refresh_timeout=5) as client:
                client.trust_env = False
                metadata = read_table(client, contract.table)
        report = assess(contract, metadata, source="synthetic" if args.synthetic else "live")
        if args.save_for:
            from .run_readiness import save_report
            with psycopg.connect(os.environ["ENTERPRISEOPS_READINESS_DSN"], connect_timeout=5) as connection:
                report = save_report(connection, *args.save_for, report)
    except psycopg.Error:
        parser.exit(2, "Could not persist readiness evidence for this assignment.\n")
    except ValidationError:
        parser.exit(2, "Invalid readiness contract or table metadata.\n")
    except (GoogleAuthError, RequestException, OSError):
        parser.exit(2, "Could not read the configured source or authenticate the metadata request.\n")
    except ValueError as error:
        parser.exit(2, f"{error}\n")
    print(json.dumps(report, indent=2))
    return 0 if report["schema_ready"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
