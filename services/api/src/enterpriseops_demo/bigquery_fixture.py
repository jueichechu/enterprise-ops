"""Prepare two synthetic daily tables and matching readiness contracts for a fixture run."""

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

from enterpriseops_api.integrations.bigquery_readiness import Contract, TableRef


def prepare(project: str, dataset: str, output: Path, checked_at: datetime) -> None:
    examples = Path(__file__).resolve().parents[2] / "examples" / "readiness"
    bundles = {}
    for name, key, timestamp, age in (
        ("northstar", "customer_id", "event_time", 10),
        ("contoso", "account_key", "recorded_at", 75),
    ):
        reference = TableRef(projectId=project, datasetId=dataset, tableId=f"{name}_daily")
        config = json.loads((examples / f"{name}.contract.json").read_text())
        config["table"] = reference.model_dump()
        config["fields"]["customer"]["mode"] = "NULLABLE"
        contract = Contract.model_validate(config)
        keys = ["fixture-a", "fixture-b"] if name == "northstar" else ["fixture-c", " fixture-c ", None]
        rows = [{key: value, timestamp: (checked_at - timedelta(minutes=age)).isoformat()} for value in keys]
        schema = [{"name": column.column, "type": column.type, "mode": column.mode} for column in contract.fields.values()]
        bundles[f"{name}.schema.json"] = json.dumps(schema, indent=2)
        bundles[f"{name}.rows.ndjson"] = "\n".join(json.dumps(row) for row in rows)
        bundles[f"{name}.contract.json"] = contract.model_dump_json(indent=2, exclude_none=True)
        bundles[f"{name}.metadata.json"] = json.dumps({
            "type": "TABLE", "etag": "synthetic-fixture", "tableReference": reference.model_dump(),
            "schema": {"fields": schema}, "timePartitioning": {"type": "DAY", "field": timestamp},
            "synthetic_rows": {"checked_at": checked_at.isoformat(), "rows": rows},
        }, indent=2)

    output.mkdir(parents=True, exist_ok=False)
    for filename, content in bundles.items():
        (output / filename).write_text(content + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project")
    parser.add_argument("dataset")
    parser.add_argument("output", type=Path, help="New local directory")
    args = parser.parse_args()
    prepare(args.project, args.dataset, args.output, datetime.now(timezone.utc))


if __name__ == "__main__":
    main()
