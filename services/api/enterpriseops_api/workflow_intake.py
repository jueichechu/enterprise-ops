"""Persist a validated workflow submission before acknowledging it to the caller."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from psycopg import Connection
from psycopg.pq import TransactionStatus
from psycopg.rows import tuple_row
from psycopg.types.json import Jsonb
from pydantic import JsonValue


class OperationConflict(ValueError):
    """The same operation ID was used for a different request in this run."""


@dataclass(frozen=True)
class RunScope:
    """A tenant, environment, and run already authorized by the calling service."""

    tenant_id: str
    environment: str
    run_id: UUID

    def __post_init__(self) -> None:
        if not self.tenant_id.strip() or not self.environment.strip():
            raise ValueError("Tenant and environment are required for workflow intake.")

    @property
    def key(self) -> tuple[str, str, UUID]:
        return self.tenant_id, self.environment, self.run_id


@dataclass(frozen=True)
class AcceptedTask:
    task_id: UUID
    operation_id: UUID
    accepted_at: datetime


@contextmanager
def _scoped_transaction(connection: Connection, scope: RunScope) -> Iterator[None]:
    if connection.info.transaction_status != TransactionStatus.IDLE:
        raise ValueError("Workflow intake requires an idle connection so it can commit its own transaction.")

    with connection.transaction():
        connection.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        connection.execute(
            """SELECT set_config('enterpriseops.tenant_id', %s, true),
                      set_config('enterpriseops.environment', %s, true),
                      set_config('enterpriseops.run_id', %s, true)""",
            (scope.tenant_id, scope.environment, str(scope.run_id)),
        )
        yield


def accept_task(
    connection: Connection,
    scope: RunScope,
    operation_id: UUID,
    request: dict[str, JsonValue],
) -> AcceptedTask:
    """Return the original committed receipt on a replay with the same normalized request."""
    key = (*scope.key, operation_id)
    payload = Jsonb(request)
    with _scoped_transaction(connection, scope), connection.cursor(row_factory=tuple_row) as cursor:
        cursor.execute(
            """INSERT INTO enterpriseops_workflow.accepted_tasks
                       (tenant_id, environment, run_id, operation_id, request)
               VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (tenant_id, environment, run_id, operation_id) DO NOTHING
               RETURNING task_id, operation_id, accepted_at""",
            (*key, payload),
        )
        inserted = cursor.fetchone()
        if inserted is not None:
            cursor.execute(
                """INSERT INTO enterpriseops_workflow.dispatch_outbox
                           (tenant_id, environment, run_id, task_id)
                   VALUES (%s, %s, %s, %s)""",
                (*scope.key, inserted[0]),
            )
            return AcceptedTask(*inserted)

        # A concurrent insert can win after our INSERT snapshot. This SELECT gets a new snapshot.
        cursor.execute(
            """SELECT task_id, operation_id, accepted_at
                 FROM enterpriseops_workflow.accepted_tasks
                WHERE tenant_id = %s AND environment = %s AND run_id = %s AND operation_id = %s
                  AND request = %s""",
            (*key, payload),
        )
        existing = cursor.fetchone()
        if existing is None:
            raise OperationConflict("This operation ID was already accepted with a different request.")
        return AcceptedTask(*existing)


def get_task(connection: Connection, scope: RunScope, task_id: UUID) -> AcceptedTask | None:
    with _scoped_transaction(connection, scope), connection.cursor(row_factory=tuple_row) as cursor:
        cursor.execute(
            """SELECT task_id, operation_id, accepted_at
                 FROM enterpriseops_workflow.accepted_tasks
                WHERE tenant_id = %s AND environment = %s AND run_id = %s AND task_id = %s""",
            (*scope.key, task_id),
        )
        record = cursor.fetchone()
        return AcceptedTask(*record) if record is not None else None
