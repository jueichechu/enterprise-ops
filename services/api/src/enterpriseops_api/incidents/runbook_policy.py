"""Bind rollback review to the exact incident runbook used as evidence."""
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
import json

from google.auth.exceptions import GoogleAuthError
from pydantic import BaseModel, ConfigDict, TypeAdapter

from enterpriseops_api.simulation.deployments import deployment_incident_ids
from enterpriseops_api.integrations.gcs_runbooks import RunbookEvidence, RunbookReadError, RunbookSource, read_configured_runbook
from enterpriseops_api.integrations.incident_deployments import IncidentId, ScopeLabel
from enterpriseops_api.workflows.workflow_intake import RunScope

class Binding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    tenant_id: ScopeLabel
    environment: ScopeLabel
    incident_id: IncidentId
    bucket: str
    object_name: str


Sources = dict[tuple[str, str, str], RunbookSource]
Reader = Callable[[RunbookSource], RunbookEvidence]


def configured_runbooks(raw: str | None) -> Sources:
    sources: Sources = {}
    if raw is not None:
        for item in TypeAdapter(list[Binding]).validate_json(raw):
            key = (item.tenant_id, item.environment, item.incident_id)
            if key in sources:
                raise ValueError("Duplicate incident runbook binding.")
            sources[key] = RunbookSource(item.bucket, item.object_name)
    return sources



class RunbookBlocked(ValueError):
    pass


def runbook_reference(evidence: RunbookEvidence) -> str:
    version = evidence.version
    data = [version.bucket, version.name, version.generation, version.metageneration, evidence.sha256]
    return "runbook-sha256/" + sha256(json.dumps(data, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class RunbookPolicy:
    sources: Sources
    reader: Reader = read_configured_runbook

    def verify(self, scope: RunScope, refs: tuple[str, ...]) -> None:
        pins = [ref for ref in refs if ref.startswith("runbook-sha256/")]
        incidents = deployment_incident_ids(refs)
        matches = [self.sources[(scope.tenant_id, scope.environment, incident)] for incident in incidents
                   if (scope.tenant_id, scope.environment, incident) in self.sources]
        if not pins and not matches:
            return
        if len(incidents) != 1 or len(matches) != 1 or len(pins) != 1:
            raise RunbookBlocked("The proposal needs one linked runbook for its incident.")
        if not any(ref.startswith("deployment-records/") for ref in refs):
            raise RunbookBlocked("The proposal needs a linked deployment record as well as its runbook.")
        try:
            evidence = self.reader(matches[0])
        except (RunbookReadError, GoogleAuthError):
            raise RunbookBlocked("The linked runbook could not be verified.") from None
        if (evidence.version.bucket, evidence.version.name) != (matches[0].bucket, matches[0].object_name) or pins[0] != runbook_reference(evidence):
            raise RunbookBlocked("The runbook version differs from the proposed evidence.")
