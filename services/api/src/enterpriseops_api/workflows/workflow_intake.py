"""Persist workflow submissions, worker leases, and committed task results."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from psycopg import Connection, Cursor
from psycopg.pq import TransactionStatus
from psycopg.rows import tuple_row
from psycopg.types.json import Jsonb
from pydantic import JsonValue


class OperationConflict(ValueError):
    """The same operation ID was used for a different request in this run."""


class LeaseLost(RuntimeError):
    """The supplied lease cannot commit this result."""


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


@dataclass(frozen=True)
class TaskLease:
    task_id: UUID
    version: int
    expires_at: datetime
    request: dict[str, JsonValue]


@dataclass(frozen=True)
class TaskResult:
    completed_at: datetime
    result: dict[str, JsonValue]


@contextmanager
def workflow_transaction(connection: Connection) -> Iterator[None]:
    if connection.info.transaction_status != TransactionStatus.IDLE:
        raise ValueError("Workflow operations require an idle connection so they can commit their own transaction.")

    with connection.transaction():
        connection.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        yield


def bind_run_scope(connection: Connection, scope: RunScope) -> None:
    connection.execute(
        """SELECT set_config('enterpriseops.tenant_id', %s, true),
                  set_config('enterpriseops.environment', %s, true),
                  set_config('enterpriseops.run_id', %s, true)""",
        (scope.tenant_id, scope.environment, str(scope.run_id)),
    )


@contextmanager
def scoped_transaction(connection: Connection, scope: RunScope) -> Iterator[None]:
    with workflow_transaction(connection):
        bind_run_scope(connection, scope)
        yield


def accept_task(
    connection: Connection,
    scope: RunScope,
    operation_id: UUID,
    request: dict[str, JsonValue],
) -> AcceptedTask:
    """Return the original committed receipt on a replay with the same normalized request."""
    with scoped_transaction(connection, scope), connection.cursor(row_factory=tuple_row) as cursor:
        return enqueue_task(cursor, scope, operation_id, request)


def enqueue_task(
    cursor: Cursor,
    scope: RunScope,
    operation_id: UUID,
    request: dict[str, JsonValue],
) -> AcceptedTask:
    """Enqueue work inside the caller's run-scoped transaction."""
    key = (*scope.key, operation_id)
    payload = Jsonb(request)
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
    with scoped_transaction(connection, scope), connection.cursor(row_factory=tuple_row) as cursor:
        cursor.execute(
            """SELECT task_id, operation_id, accepted_at
                 FROM enterpriseops_workflow.accepted_tasks
                WHERE tenant_id = %s AND environment = %s AND run_id = %s AND task_id = %s""",
            (*scope.key, task_id),
        )
        record = cursor.fetchone()
        return AcceptedTask(*record) if record is not None else None


def _lock_delivery(cursor: Cursor, scope: RunScope, task_id: UUID) -> bool:
    cursor.execute(
        """SELECT 1 FROM enterpriseops_workflow.dispatch_outbox
            WHERE tenant_id = %s AND environment = %s AND run_id = %s AND task_id = %s
            FOR NO KEY UPDATE""",
        (*scope.key, task_id),
    )
    return cursor.fetchone() is not None


def require_current_lease(cursor: Cursor, scope: RunScope, lease: TaskLease, operation_id: UUID) -> None:
    """Lock the delivery and check its lease before committing a transactional effect."""
    if not _lock_delivery(cursor, scope, lease.task_id):
        raise LeaseLost("No delivery is available in this run for the supplied lease.")
    cursor.execute(
        """SELECT 1 FROM enterpriseops_workflow.dispatch_outbox AS delivery
             JOIN enterpriseops_workflow.accepted_tasks AS accepted
                ON (accepted.tenant_id, accepted.environment, accepted.run_id, accepted.task_id)
                   = (delivery.tenant_id, delivery.environment, delivery.run_id, delivery.task_id)
            WHERE (delivery.tenant_id, delivery.environment, delivery.run_id, delivery.task_id)
                   = (%s, %s, %s, %s)
              AND delivery.lease_version = %s AND delivery.lease_expires_at > statement_timestamp()
              AND accepted.operation_id = %s AND accepted.request = %s""",
        (*scope.key, lease.task_id, lease.version, operation_id, Jsonb(lease.request)),
    )
    if cursor.fetchone() is None:
        raise LeaseLost("The lease expired, was replaced, or does not match the queued operation.")


def claim_task(
    connection: Connection,
    scope: RunScope,
    task_id: UUID,
    *,
    lease_for: timedelta = timedelta(seconds=30),
) -> TaskLease | None:
    """Claim a queued task or recover an expired claim within an authorized run."""
    if lease_for <= timedelta(0):
        raise ValueError("A task lease must have a positive duration.")

    with scoped_transaction(connection, scope), connection.cursor(row_factory=tuple_row) as cursor:
        if not _lock_delivery(cursor, scope, task_id):
            return None

        # Read the database clock in a new statement after any wait for the row lock.
        cursor.execute(
            """UPDATE enterpriseops_workflow.dispatch_outbox AS delivery
                  SET lease_version = delivery.lease_version + 1,
                      lease_expires_at = statement_timestamp() + %s
                 FROM enterpriseops_workflow.accepted_tasks AS accepted
                WHERE (delivery.tenant_id, delivery.environment, delivery.run_id, delivery.task_id)
                      = (%s, %s, %s, %s)
                  AND (accepted.tenant_id, accepted.environment, accepted.run_id, accepted.task_id)
                      = (delivery.tenant_id, delivery.environment, delivery.run_id, delivery.task_id)
                  AND delivery.completed_at IS NULL
                  AND (delivery.lease_expires_at IS NULL OR delivery.lease_expires_at <= statement_timestamp())
                RETURNING delivery.task_id, delivery.lease_version, delivery.lease_expires_at, accepted.request""",
            (lease_for, *scope.key, task_id),
        )
        claimed = cursor.fetchone()
        return TaskLease(*claimed) if claimed is not None else None


def complete_task(
    connection: Connection,
    scope: RunScope,
    lease: TaskLease,
    result: dict[str, JsonValue],
) -> TaskResult:
    """Commit one result for the current lease or recover the same committed result on replay."""
    key = (*scope.key, lease.task_id, lease.version)
    payload = Jsonb(result)
    with scoped_transaction(connection, scope), connection.cursor(row_factory=tuple_row) as cursor:
        if not _lock_delivery(cursor, scope, lease.task_id):
            raise LeaseLost("No delivery is available in this run for the supplied lease.")

        cursor.execute(
            """UPDATE enterpriseops_workflow.dispatch_outbox
                  SET lease_expires_at = NULL, completed_at = statement_timestamp(), result = %s
                WHERE tenant_id = %s AND environment = %s AND run_id = %s AND task_id = %s
                  AND lease_version = %s AND lease_expires_at > statement_timestamp()
                RETURNING completed_at, result""",
            (payload, *key),
        )
        completed = cursor.fetchone()
        if completed is not None:
            return TaskResult(*completed)

        cursor.execute(
            """SELECT completed_at, result
                 FROM enterpriseops_workflow.dispatch_outbox
                WHERE tenant_id = %s AND environment = %s AND run_id = %s AND task_id = %s
                  AND lease_version = %s AND result = %s""",
            (*key, payload),
        )
        existing = cursor.fetchone()
        if existing is None:
            raise LeaseLost("The lease expired, was replaced, or has a different committed result.")
        return TaskResult(*existing)


def get_task_result(connection: Connection, scope: RunScope, task_id: UUID) -> TaskResult | None:
    with scoped_transaction(connection, scope), connection.cursor(row_factory=tuple_row) as cursor:
        cursor.execute(
            """SELECT completed_at, result
                 FROM enterpriseops_workflow.dispatch_outbox
                WHERE tenant_id = %s AND environment = %s AND run_id = %s AND task_id = %s
                  AND completed_at IS NOT NULL""",
            (*scope.key, task_id),
        )
        record = cursor.fetchone()
        return TaskResult(*record) if record is not None else None
