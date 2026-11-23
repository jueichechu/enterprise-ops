from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict


class DeploymentDetail(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    kind: Literal["deployment"]
    change: str
    previousRelease: str
    deployedRelease: str


class DeploymentEvidence(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    id: str
    customerId: str
    incidentId: str
    title: str
    source: str
    sourceRecordId: str
    observedAt: AwareDatetime
    summary: str
    notice: str
    detail: DeploymentDetail
