from __future__ import annotations

from collections.abc import Iterable
from contextlib import closing
from pathlib import Path
import re
import sqlite3
from typing import Literal, TYPE_CHECKING

from enterpriseops_api.models import DeploymentEvidence

if TYPE_CHECKING:
    from enterpriseops_api.simulation.simulator import RollbackProposal


DEFAULT_DATABASE = Path(__file__).resolve().parents[3] / ".data" / "evidence.sqlite3"

ReleaseEvidenceFailure = Literal["release_evidence_unavailable", "release_evidence_mismatch"]
LEDGER_UNAVAILABLE = "The proposal release evidence is unavailable."
REFERENCE_MISMATCH = "The release evidence reference does not match the proposal."
RECORD_MISMATCH = "The release evidence does not match the proposal."
LEGACY_RELEASE_EVIDENCE_REASONS: dict[str, ReleaseEvidenceFailure] = {
    LEDGER_UNAVAILABLE: "release_evidence_unavailable",
    REFERENCE_MISMATCH: "release_evidence_mismatch",
    RECORD_MISMATCH: "release_evidence_mismatch",
}


class ReleaseEvidenceUnavailable(ValueError):
    """The proposed rollback's linked release record could not be validated."""

    def __init__(self, message: str, *, reason_code: ReleaseEvidenceFailure = "release_evidence_mismatch"):
        super().__init__(message)
        self.reason_code = reason_code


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


def deployment_incident_ids(evidence_refs: Iterable[str]) -> set[str]:
    return {match[1] for reference in evidence_refs
            if (match := re.fullmatch(r"deployment-(INC-[0-9]{1,12})", reference))}


def read_bound_release(database: Path | None, tenant_id: str, proposal: RollbackProposal) -> DeploymentEvidence | None:
    references = {ref for ref in proposal.evidence_refs if ref.startswith("deployment-records/")}
    if not references:
        return None
    reference = deployment_record_id(tenant_id, proposal.service_id, proposal.expected_release)
    incidents = deployment_incident_ids(proposal.evidence_refs)
    if references != {reference} or len(incidents) != 1:
        raise ReleaseEvidenceUnavailable(REFERENCE_MISMATCH)
    if database is None:
        raise ReleaseEvidenceUnavailable(LEDGER_UNAVAILABLE, reason_code="release_evidence_unavailable")
    try:
        evidence = read_deployment(database, tenant_id, next(iter(incidents)))
    except (OSError, sqlite3.Error, ValueError):
        raise ReleaseEvidenceUnavailable(LEDGER_UNAVAILABLE, reason_code="release_evidence_unavailable") from None
    if evidence is None:
        raise ReleaseEvidenceUnavailable(LEDGER_UNAVAILABLE, reason_code="release_evidence_unavailable")
    if (evidence.sourceRecordId, evidence.detail.deployedRelease, evidence.detail.previousRelease) != (
        reference, proposal.expected_release, proposal.rollback_release,
    ):
        raise ReleaseEvidenceUnavailable(RECORD_MISMATCH)
    return evidence
