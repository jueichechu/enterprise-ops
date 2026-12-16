"""Shared contract for the queue and its dedicated HTTP worker."""

from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from enterpriseops_api.workflows.workflow_intake import RunScope


WORKER_PATH = "/internal/workflow/deliver"


def worker_origin(value: str) -> str:
    url = urlsplit(value)
    if (
        url.scheme != "https" or url.hostname is None or url.username is not None
        or url.path not in ("", "/") or url.query or url.fragment or any(char.isspace() for char in value)
    ):
        raise ValueError("Configure the HTTPS origin of the private worker service.")
    if url.port is not None and url.port == 0:
        raise ValueError("Configure a valid worker port.")
    return url.geturl().removesuffix("/")


ScopeName = Annotated[str, Field(pattern=r"\S")]


class DeliveryMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tenant_id: ScopeName
    environment: ScopeName
    run_id: UUID
    task_id: UUID

    @property
    def scope(self) -> RunScope:
        return RunScope(self.tenant_id, self.environment, self.run_id)
