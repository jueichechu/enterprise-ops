from contextlib import closing
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from pydantic import TypeAdapter

from enterpriseops_api.simulation.deployments import DEFAULT_DATABASE
from enterpriseops_api.models import DeploymentEvidence

FIXTURE = Path(__file__).with_name("deployments.json")


def seed(database: Path) -> None:
    records = TypeAdapter(list[DeploymentEvidence]).validate_json(FIXTURE.read_bytes())
    database.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="seed-", dir=database.parent) as directory:
        replacement = Path(directory) / database.name
        with closing(sqlite3.connect(replacement)) as connection, connection:
            connection.execute(
                "CREATE TABLE deployments (customer_id TEXT NOT NULL, incident_id TEXT NOT NULL, "
                "payload TEXT NOT NULL, PRIMARY KEY (customer_id, incident_id))"
            )
            connection.executemany(
                "INSERT INTO deployments VALUES (?, ?, ?)",
                [(record.customerId, record.incidentId, record.model_dump_json()) for record in records],
            )
        replacement.replace(database)


if __name__ == "__main__":
    database = Path(os.environ.get("ENTERPRISEOPS_EVIDENCE_DB", DEFAULT_DATABASE))
    seed(database)
    print("Seeded synthetic deployment evidence:", database)
