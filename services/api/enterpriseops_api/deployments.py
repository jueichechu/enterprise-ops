from contextlib import closing
from pathlib import Path
import sqlite3

from .models import DeploymentEvidence


DEFAULT_DATABASE = Path(__file__).resolve().parents[1] / ".data" / "evidence.sqlite3"


def deployment_record_id(customer_id: str, service_id: str, deployed_release: str) -> str:
    return f"deployment-records/{customer_id}/{service_id}@{deployed_release}"


def check_store(database: Path) -> None:
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        connection.execute("SELECT payload FROM deployments LIMIT 1").fetchone()


def read_deployment(database: Path, customer_id: str, incident_id: str) -> DeploymentEvidence | None:
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        row = connection.execute(
            "SELECT payload FROM deployments WHERE customer_id = ? AND incident_id = ?",
            (customer_id, incident_id),
        ).fetchone()
    if row is None:
        return None
    evidence = DeploymentEvidence.model_validate_json(row[0])
    if (evidence.customerId, evidence.incidentId) != (customer_id, incident_id):
        raise ValueError("Deployment record scope does not match its index.")
    return evidence
