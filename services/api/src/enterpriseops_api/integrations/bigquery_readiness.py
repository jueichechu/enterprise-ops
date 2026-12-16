"""Assess a configured BigQuery table against a customer's integration contract."""

import argparse
import json
import os
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID, uuid4

import psycopg
import google.auth
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, model_validator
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


class FreshnessPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    field: Identifier
    max_age_minutes: Annotated[int, Field(ge=1, le=43_200)]
    max_bytes_billed: Annotated[int, Field(ge=1, le=100 * 1024 * 1024)]


class KeyCounts(BaseModel):
    rows: Annotated[int, Field(ge=0)]
    missing: Annotated[int, Field(ge=0)]
    duplicates: Annotated[int, Field(ge=0)]

    @model_validator(mode="after")
    def valid_counts(self):
        if self.missing + self.duplicates > self.rows or (self.duplicates and self.missing + self.duplicates == self.rows):
            raise ValueError("Inconsistent key counts.")
        return self


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    checked_at: AwareDatetime
    latest_at: AwareDatetime | None
    key_counts: KeyCounts | None = None
    query_job: Text | None = None
    bytes_processed: Annotated[int, Field(ge=0)] | None = None


class SyntheticRows(BaseModel):
    checked_at: AwareDatetime
    rows: Annotated[list[dict[Identifier, str | None]], Field(max_length=1000)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tenant: Text
    environment: Text
    table: TableRef
    fields: Annotated[dict[Identifier, ColumnRequirement], Field(min_length=1, max_length=100)]
    partition_field: Identifier | None = None
    freshness: FreshnessPolicy | None = None
    unique_key: Identifier | None = None

    @model_validator(mode="after")
    def unique_mappings(self):
        columns = [field.column.casefold() for field in self.fields.values()]
        if len(set(columns)) != len(columns):
            raise ValueError("Map each logical field to a distinct source column.")
        if self.freshness:
            mapping = self.fields.get(self.freshness.field)
            if not mapping or mapping.type != "TIMESTAMP" or mapping.mode == "REPEATED":
                raise ValueError("Freshness requires a mapped scalar TIMESTAMP field.")
        if self.unique_key:
            key = self.fields.get(self.unique_key)
            if not self.freshness or not key or key.type != "STRING" or key.mode == "REPEATED":
                raise ValueError("Key checks require a freshness window and a mapped scalar STRING key.")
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
    rangePartitioning: dict | None = None
    synthetic_rows: SyntheticRows | None = None


def bounded_body(response) -> bytes:
    body = bytearray()
    for chunk in response.iter_content(16384):
        if len(body) + len(chunk) > LIMIT:
            raise ValueError("BigQuery response limit exceeded.")
        body.extend(chunk)
    return bytes(body)


def read_table(client: Session, table: TableRef) -> Metadata:
    url = f"https://bigquery.googleapis.com/bigquery/v2/projects/{table.projectId}/datasets/{table.datasetId}/tables/{table.tableId}"
    with client.get(
        url, params={"fields": "tableReference,etag,type,schema(fields(name,type,mode)),timePartitioning(type,field),rangePartitioning(field)"},
        allow_redirects=False, timeout=(3, 5), stream=True,
    ) as response:
        if response.status_code != 200:
            raise ValueError(f"Table metadata request failed with HTTP {response.status_code}.")
        metadata = Metadata.model_validate_json(bounded_body(response))
    if metadata.tableReference != table:
        raise ValueError("BigQuery returned a different table.")
    return metadata


def freshness_column(contract: Contract, metadata: Metadata) -> str | None:
    if metadata.tableReference != contract.table or not contract.freshness:
        raise ValueError("Freshness requires a matching table and policy.")
    column = contract.fields[contract.freshness.field].column
    if metadata.type != "TABLE" or metadata.rangePartitioning is not None:
        return None
    if metadata.timePartitioning or contract.partition_field:
        partition = metadata.timePartitioning.field if metadata.timePartitioning else None
        if not partition or partition.casefold() != column.casefold():
            return None
    return next((column for field in metadata.table_schema.fields
                 if field.name.casefold() == column.casefold() and field.type == "TIMESTAMP"
                 and field.mode != "REPEATED"), None)


def key_column(contract: Contract, metadata: Metadata) -> str | None:
    if not contract.unique_key:
        return None
    name = contract.fields[contract.unique_key].column
    return next((name for field in metadata.table_schema.fields if field.name.casefold() == name.casefold()
                 and field.type == "STRING" and field.mode != "REPEATED"), None)


def query_freshness(client: Session, contract: Contract, metadata: Metadata, project: str,
                    *, dry_run: bool = False) -> Observation | int:
    column = freshness_column(contract, metadata)
    policy = contract.freshness
    if not column or not policy:
        raise ValueError("Freshness query requires a compatible timestamp and partition mapping.")
    if not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", project):
        raise ValueError("Configure a valid query project ID.")
    checked = datetime.now(timezone.utc)
    since = checked - timedelta(minutes=2 * policy.max_age_minutes)
    ref = contract.table
    table = f"{ref.projectId}.{ref.datasetId}.{ref.tableId}"
    projections = [f"STRING(MAX(`{column}`), 'UTC') AS latest_at"]
    key = key_column(contract, metadata)
    parameters = [{"name": "since", "parameterType": {"type": "TIMESTAMP"},
                   "parameterValue": {"value": since.isoformat()}}]
    if key:
        in_window = f"`{column}` <= @checked"
        parameters.append({"name": "checked", "parameterType": {"type": "TIMESTAMP"},
                           "parameterValue": {"value": checked.isoformat()}})
        normalized = f"NULLIF(TRIM(`{key}`), '')"
        present_key = f"IF({in_window}, {normalized}, NULL)"
        projections.extend([f"COUNTIF({in_window}) AS row_count",
                            f"COUNTIF({in_window} AND {normalized} IS NULL) AS missing_keys",
                            f"COUNT({present_key}) - COUNT(DISTINCT {present_key}) AS duplicate_keys"])
    query = f"SELECT {', '.join(projections)} FROM `{table}` WHERE `{column}` >= @since"
    body = {
        "query": query, "useLegacySql": False, "useQueryCache": False, "dryRun": dry_run,
        "maxResults": 1, "maximumBytesBilled": str(policy.max_bytes_billed),
        "timeoutMs": 8000, "jobTimeoutMs": "8000", "requestId": str(uuid4()),
        "parameterMode": "NAMED", "queryParameters": parameters,
    }
    with client.post(f"https://bigquery.googleapis.com/bigquery/v2/projects/{project}/queries", json=body,
                     allow_redirects=False, timeout=(3, 12), stream=True) as response:
        if response.status_code != 200:
            raise ValueError(f"Freshness query failed with HTTP {response.status_code}.")
        result = json.loads(bounded_body(response))
    if not isinstance(result, dict) or not re.fullmatch(r"[0-9]+", str(result.get("totalBytesProcessed", ""))):
        raise ValueError("Missing BigQuery scan statistics.")
    processed = int(result["totalBytesProcessed"])
    if dry_run:
        return processed
    if result.get("jobComplete") is not True or result.get("errors"):
        raise ValueError("BigQuery did not return a completed freshness observation.")
    try:
        row, = result["rows"]
        values = [cell["v"] for cell in row["f"]]
        counts = None
        if key:
            value, rows, missing, duplicates = values
            counts = KeyCounts(rows=rows, missing=missing, duplicates=duplicates)
        else:
            value, = values
        latest = None if value is None else datetime.fromisoformat(value)
    except (KeyError, ValueError, TypeError):
        raise ValueError("Invalid timestamp aggregate from BigQuery.") from None
    job = result.get("jobReference") or {}
    if not isinstance(job, dict) or job.get("projectId") != project or not job.get("jobId"):
        raise ValueError("Missing BigQuery job provenance.")
    return Observation(checked_at=checked, latest_at=latest, key_counts=counts, query_job=f"{project}:{job['jobId']}",
                       bytes_processed=processed)


def assess(contract: Contract, metadata: Metadata, *, source: Literal["live", "synthetic"],
           observation: Observation | None = None) -> dict:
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
    freshness = {}
    if contract.freshness:
        policy = contract.freshness
        column = contract.fields[policy.field].column
        if source == "synthetic" and observation is None and metadata.synthetic_rows and freshness_column(contract, metadata):
            fixture = metadata.synthetic_rows
            cutoff = fixture.checked_at - timedelta(minutes=2 * policy.max_age_minutes)
            timestamps = []
            keys = []
            key = key_column(contract, metadata)
            for row in fixture.rows:
                raw = row.get(column)
                if raw is None:
                    continue
                timestamp = datetime.fromisoformat(raw)
                if timestamp.utcoffset() is None:
                    raise ValueError("Fixture timestamps require a timezone.")
                if timestamp >= cutoff:
                    timestamps.append(timestamp)
                    if key and timestamp <= fixture.checked_at:
                        keys.append((row.get(key) or "").strip())
            counts = None
            if key:
                present = [value for value in keys if value]
                counts = KeyCounts(rows=len(keys), missing=len(keys) - len(present),
                                   duplicates=len(present) - len(set(present)))
            observation = Observation(checked_at=fixture.checked_at, latest_at=max(timestamps, default=None),
                                      key_counts=counts)
        latest = observation.latest_at if observation else None
        state = "unchecked"
        if not freshness_column(contract, metadata):
            state, latest = "incompatible", None
        elif observation:
            if latest is None or latest < observation.checked_at - timedelta(minutes=2 * policy.max_age_minutes):
                state, latest = "no_recent_rows", None
            else:
                age = observation.checked_at - latest
                if age < timedelta(0):
                    state = "future"
                elif age <= timedelta(minutes=policy.max_age_minutes):
                    state = "current"
                else:
                    state = "stale"
        freshness["freshness"] = {"status": state, "column": column, "max_age_minutes": policy.max_age_minutes,
                                  "checked_at": observation.checked_at.isoformat() if observation and state != "incompatible" else None,
                                  "latest_at": latest.isoformat() if latest else None}
        if contract.unique_key:
            counts = observation.key_counts if observation else None
            quality_status = "unchecked"
            if state == "incompatible" or not key_column(contract, metadata):
                quality_status, counts = "incompatible", None
            elif counts is not None:
                if not counts.rows:
                    quality_status = "empty_window"
                elif counts.missing or counts.duplicates:
                    quality_status = "defects"
                else:
                    quality_status = "passed"
            freshness["key_quality"] = {"column": contract.fields[contract.unique_key].column,
                                        "status": quality_status,
                                        "counts": counts.model_dump() if counts is not None else None}
        if observation and observation.query_job:
            freshness["freshness"].update(query_job=observation.query_job, bytes_processed=observation.bytes_processed)
    return {
        **freshness,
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
    stage = parser.add_mutually_exclusive_group()
    stage.add_argument("--profile-only", action="store_true", help="Commit the source profile and stop before review")
    stage.add_argument("--resume", action="store_true", help="Finish from the recorded profile without source access")
    parser.add_argument("--reviewer-python", type=Path, help="Interpreter with the isolated CrewAI reviewer installed")
    parser.add_argument("--query-project", help="Execute the configured row freshness query in this project")
    parser.add_argument("--dry-run", action="store_true", help="Estimate the freshness query scan and exit")
    args = parser.parse_args()
    if args.dry_run and (not args.query_project or args.save_for):
        parser.error("--dry-run requires --query-project and cannot save an assessment.")
    if args.synthetic and args.query_project:
        parser.error("Choose synthetic evidence or a BigQuery project.")
    if (args.profile_only or args.resume or args.reviewer_python) and not args.save_for:
        parser.error("Assessment stages require --save-for.")
    if args.resume and (args.synthetic or args.query_project):
        parser.error("Resume uses the recorded source profile.")
    if args.profile_only and args.reviewer_python:
        parser.error("Select --reviewer-python when finishing the profile.")
    observation = None
    if args.save_for and not os.environ.get("ENTERPRISEOPS_READINESS_DSN"):
        parser.error("Configure the readiness writer database login before saving.")
    try:
        contract = Contract.model_validate_json(args.contract.read_bytes())
        if not args.resume:
            if args.synthetic:
                metadata = Metadata.model_validate_json(args.synthetic.read_bytes())
            else:
                credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/bigquery.readonly"])
                with AuthorizedSession(credentials, max_refresh_attempts=0, refresh_timeout=5) as client:
                    client.trust_env = False
                    metadata = read_table(client, contract.table)
                    if args.query_project:
                        if args.dry_run or freshness_column(contract, metadata):
                            observation = query_freshness(client, contract, metadata, args.query_project, dry_run=args.dry_run)
                            if args.dry_run:
                                print(json.dumps({"estimated_bytes": observation, "max_bytes_billed": contract.freshness.max_bytes_billed}))
                                return 0 if observation <= contract.freshness.max_bytes_billed else 1
                            if read_table(client, contract.table).etag != metadata.etag:
                                raise ValueError("Table metadata changed during the freshness check.")
            report = assess(contract, metadata, source="synthetic" if args.synthetic else "live", observation=observation)
        if args.save_for:
            from enterpriseops_api.readiness.readiness_stages import finish_profile, record_profile
            with psycopg.connect(os.environ["ENTERPRISEOPS_READINESS_DSN"], connect_timeout=5) as connection:
                if not args.resume:
                    report = record_profile(connection, contract, *args.save_for, report)
                if args.profile_only:
                    print(json.dumps({"stage": "profiled", "assessment_id": str(args.save_for[2]), "etag": report["etag"]}))
                    return 0
                report = finish_profile(connection, contract, *args.save_for, args.reviewer_python)
    except subprocess.TimeoutExpired:
        parser.exit(2, "Review timed out. Resume the saved profile.\n")
    except psycopg.Error:
        parser.exit(2, "Could not persist readiness evidence for this assignment.\n")
    except ValidationError:
        parser.exit(2, "Invalid readiness contract or table metadata.\n")
    except (GoogleAuthError, RequestException, OSError):
        parser.exit(2, "Could not read the configured source or authenticate the metadata request.\n")
    except ValueError as error:
        parser.exit(2, f"{error}\n")
    print(json.dumps(report, indent=2))
    ready = (report["schema_ready"] and report.get("freshness", {}).get("status", "current") == "current"
             and report.get("key_quality", {}).get("status", "passed") == "passed")
    return 0 if ready else 1


if __name__ == "__main__":
    raise SystemExit(main())
