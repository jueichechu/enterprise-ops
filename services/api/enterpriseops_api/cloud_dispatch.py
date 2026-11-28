"""Submit and reconcile bounded batches of durable workflow deliveries."""

import argparse
from base64 import b64encode
from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
import json
import os
import re
from uuid import UUID

import google.auth
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
import psycopg
from psycopg.rows import tuple_row
from requests import RequestException, Session

from .workflow_delivery import DeliveryMessage, WORKER_PATH, worker_origin
from .workflow_intake import RunScope, scoped_transaction


QUEUE_PATH = re.compile(r"projects/[A-Za-z0-9][A-Za-z0-9.:-]*/locations/[a-z0-9-]+/queues/[A-Za-z0-9_-]+")
INVOKER_EMAIL = re.compile(r"[A-Za-z0-9_-]+@[A-Za-z0-9.-]+\.gserviceaccount\.com")
TASKS_API = "https://cloudtasks.googleapis.com/v2/"
RECOVERY_DELAY = timedelta(minutes=2)
MAX_REPLACEMENTS = 2


class QueueUnavailable(RuntimeError):
    """Cloud Tasks did not confirm a named submission."""


@dataclass(frozen=True)
class CloudTasksConfig:
    queue: str
    worker_url: str
    invoker_email: str

    def __post_init__(self) -> None:
        if not QUEUE_PATH.fullmatch(self.queue) or not INVOKER_EMAIL.fullmatch(self.invoker_email):
            raise ValueError("Configure a Cloud Tasks queue resource and service account email.")
        object.__setattr__(self, "worker_url", worker_origin(self.worker_url))


class CloudTasksQueue:
    def __init__(self, config: CloudTasksConfig, session: Session) -> None:
        self.config = config
        self.session = session

    def task_name(self, delivery: DeliveryMessage, generation: int) -> str:
        key = [delivery.tenant_id, delivery.environment, str(delivery.run_id), str(delivery.task_id)]
        # Preserve the original name format for deliveries created before recovery was added.
        if generation:
            key.append(str(generation))
        digest = sha256(json.dumps(key, separators=(",", ":")).encode()).hexdigest()
        return f"{self.config.queue}/tasks/{digest}"

    def submit(self, delivery: DeliveryMessage, generation: int = 0) -> str:
        name = self.task_name(delivery, generation)
        body = delivery.model_dump_json().encode()
        task = {
            "name": name,
            "dispatchDeadline": "45s",
            "httpRequest": {
                "httpMethod": "POST",
                "url": self.config.worker_url + WORKER_PATH,
                "headers": {"Content-Type": "application/json"},
                "body": b64encode(body).decode(),
                "oidcToken": {"serviceAccountEmail": self.config.invoker_email, "audience": self.config.worker_url},
            },
        }
        url = f"{TASKS_API}{self.config.queue}/tasks"
        try:
            with self.session.post(url, json={"task": task}, timeout=7, allow_redirects=False) as response:
                status = response.status_code
                if status not in (200, 409):
                    raise QueueUnavailable(f"Cloud Tasks submission returned HTTP {status}.")
                result = response.json()
        except (GoogleAuthError, RequestException, ValueError):
            raise QueueUnavailable("Cloud Tasks did not confirm task submission.") from None
        if isinstance(result, dict):
            if status == 200 and result.get("name") == name:
                return name
            if status == 409 and _has_error(result, "ALREADY_EXISTS"):
                return name
        raise QueueUnavailable("Cloud Tasks did not confirm the expected task name.")

    def task_exists(self, name: str) -> bool:
        prefix = f"{self.config.queue}/tasks/"
        if not name.startswith(prefix) or not re.fullmatch(r"[0-9a-f]{64}", name[len(prefix):]):
            raise QueueUnavailable("The stored task name is outside the configured queue.")
        try:
            with self.session.get(f"{TASKS_API}{name}", timeout=7, allow_redirects=False) as response:
                status = response.status_code
                if status not in (200, 404):
                    raise QueueUnavailable(f"Cloud Tasks lookup returned HTTP {status}.")
                result = response.json()
        except (GoogleAuthError, RequestException, ValueError):
            raise QueueUnavailable("Cloud Tasks lookup could not be confirmed.") from None
        if isinstance(result, dict):
            if status == 200 and result.get("name") == name:
                return True
            if status == 404 and _has_error(result, "NOT_FOUND"):
                return False
        raise QueueUnavailable("Cloud Tasks lookup returned an unexpected result.")


def _has_error(body: dict, expected: str) -> bool:
    error = body.get("error")
    return isinstance(error, dict) and error.get("status") == expected


def _check_limit(limit: int) -> None:
    if not 1 <= limit <= 50:
        raise ValueError("The batch limit must be between 1 and 50.")


def dispatch_pending(
    connection: psycopg.Connection, scope: RunScope, queue: CloudTasksQueue, *, limit: int = 10,
) -> int:
    _check_limit(limit)
    with scoped_transaction(connection, scope), connection.cursor(row_factory=tuple_row) as cursor:
        pending = cursor.execute(
            """SELECT task_id, cloud_dispatch_generation
                 FROM enterpriseops_workflow.dispatch_outbox
                WHERE tenant_id = %s AND environment = %s AND run_id = %s
                  AND submitted_at IS NULL AND completed_at IS NULL
                ORDER BY enqueued_at, task_id
                LIMIT %s""",
            (*scope.key, limit),
        ).fetchall()

    for task_id, generation in pending:
        delivery = DeliveryMessage(
            tenant_id=scope.tenant_id, environment=scope.environment, run_id=scope.run_id, task_id=task_id,
        )
        name = queue.submit(delivery, generation)
        with scoped_transaction(connection, scope):
            connection.execute(
                """UPDATE enterpriseops_workflow.dispatch_outbox
                      SET cloud_task_name = %s, submitted_at = statement_timestamp()
                    WHERE tenant_id = %s AND environment = %s AND run_id = %s AND task_id = %s
                      AND submitted_at IS NULL AND cloud_dispatch_generation = %s""",
                (name, *scope.key, task_id, generation),
            )
    return len(pending)


def reconcile_pending(
    connection: psycopg.Connection, scope: RunScope, queue: CloudTasksQueue, *, limit: int = 10,
) -> dict[str, int]:
    """Check stale submissions and reserve a new queue name for confirmed missing work."""
    _check_limit(limit)
    with scoped_transaction(connection, scope), connection.cursor(row_factory=tuple_row) as cursor:
        candidates = cursor.execute(
            """SELECT task_id, cloud_task_name, cloud_dispatch_generation
                 FROM enterpriseops_workflow.dispatch_outbox
                WHERE tenant_id = %s AND environment = %s AND run_id = %s
                  AND submitted_at IS NOT NULL AND completed_at IS NULL
                  AND cloud_recovery_exhausted_at IS NULL
                  AND COALESCE(cloud_checked_at, submitted_at) <= statement_timestamp() - %s
                  AND (lease_expires_at IS NULL OR lease_expires_at <= statement_timestamp())
                ORDER BY COALESCE(cloud_checked_at, submitted_at), task_id
                LIMIT %s""",
            (*scope.key, RECOVERY_DELAY, limit),
        ).fetchall()

    summary = {"checked": 0, "requeued": 0, "exhausted": 0}
    for task_id, name, generation in candidates:
        exists = queue.task_exists(name)
        summary["checked"] += 1
        with scoped_transaction(connection, scope):
            if exists:
                connection.execute(
                    """UPDATE enterpriseops_workflow.dispatch_outbox
                          SET cloud_checked_at = statement_timestamp()
                        WHERE (tenant_id, environment, run_id, task_id) = (%s, %s, %s, %s)
                          AND cloud_task_name = %s AND completed_at IS NULL
                          AND cloud_recovery_exhausted_at IS NULL""",
                    (*scope.key, task_id, name),
                )
                continue

            # After the remote lookup, check the current row again under the update lock.
            # Keep the original business task and lease history across queue generations.
            requeue = generation < MAX_REPLACEMENTS
            reserved = connection.execute(
                """WITH decision(requeue) AS (VALUES (%s::boolean))
                   UPDATE enterpriseops_workflow.dispatch_outbox
                      SET cloud_task_name = CASE WHEN NOT requeue THEN cloud_task_name END,
                          submitted_at = CASE WHEN NOT requeue THEN submitted_at END,
                          cloud_checked_at = CASE WHEN NOT requeue THEN statement_timestamp() END,
                          cloud_recovery_exhausted_at = CASE WHEN NOT requeue THEN statement_timestamp() END,
                          cloud_dispatch_generation = cloud_dispatch_generation + requeue::integer
                     FROM decision
                    WHERE (tenant_id, environment, run_id, task_id) = (%s, %s, %s, %s)
                      AND cloud_task_name = %s AND cloud_dispatch_generation = %s
                      AND completed_at IS NULL AND cloud_recovery_exhausted_at IS NULL
                      AND (lease_expires_at IS NULL OR lease_expires_at <= clock_timestamp())""",
                (requeue, *scope.key, task_id, name, generation),
            ).rowcount
            if reserved:
                summary["requeued" if requeue else "exhausted"] += 1
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--environment", required=True)
    parser.add_argument("--run-id", type=UUID, required=True)
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--reconcile", action="store_true", help="Check stale submissions before dispatching.")
    args = parser.parse_args()
    try:
        dsn = os.environ["ENTERPRISEOPS_DISPATCHER_DSN"]
        config = CloudTasksConfig(
            os.environ["ENTERPRISEOPS_TASK_QUEUE"], os.environ["ENTERPRISEOPS_TASK_WORKER_URL"],
            os.environ["ENTERPRISEOPS_TASK_INVOKER_EMAIL"],
        )
        scope = RunScope(args.tenant, args.environment, args.run_id)
        if not dsn.strip():
            parser.error("Set ENTERPRISEOPS_DISPATCHER_DSN to the dispatcher database connection string.")
        _check_limit(args.limit)
    except KeyError as error:
        parser.error(f"Set {error.args[0]} before starting the dispatcher.")
    except ValueError as error:
        parser.error(str(error))
    try:
        credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        with AuthorizedSession(credentials, max_refresh_attempts=0, refresh_timeout=5) as session:
            with psycopg.connect(dsn, connect_timeout=5, options="-c statement_timeout=5000") as connection:
                queue = CloudTasksQueue(config, session)
                summary = reconcile_pending(connection, scope, queue, limit=args.limit) if args.reconcile else {}
                summary["submitted"] = dispatch_pending(connection, scope, queue, limit=args.limit)
    except QueueUnavailable as error:
        parser.exit(1, f"{error} Retry with the same queue and run.\n")
    except (GoogleAuthError, psycopg.Error):
        parser.exit(1, "The dispatcher could not confirm the batch. Retry with the same queue and run.\n")
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
