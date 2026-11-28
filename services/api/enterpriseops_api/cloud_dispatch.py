"""Submit a bounded batch of durable workflow deliveries to Cloud Tasks."""

import argparse
from base64 import b64encode
from dataclasses import dataclass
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

    def submit(self, delivery: DeliveryMessage) -> str:
        # The name is stable across retries, JSON field order changes, and dispatcher restarts.
        key = json.dumps(
            (delivery.tenant_id, delivery.environment, str(delivery.run_id), str(delivery.task_id)),
            separators=(",", ":"),
        ).encode()
        name = f"{self.config.queue}/tasks/{sha256(key).hexdigest()}"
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
        url = f"https://cloudtasks.googleapis.com/v2/{self.config.queue}/tasks"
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
            error = result.get("error")
            if status == 409 and isinstance(error, dict) and error.get("status") == "ALREADY_EXISTS":
                return name
        raise QueueUnavailable("Cloud Tasks did not confirm the expected task name.")


def dispatch_pending(
    connection: psycopg.Connection, scope: RunScope, queue: CloudTasksQueue, *, limit: int = 10,
) -> int:
    if not 1 <= limit <= 50:
        raise ValueError("The submission limit must be between 1 and 50.")
    with scoped_transaction(connection, scope), connection.cursor(row_factory=tuple_row) as cursor:
        pending = cursor.execute(
            """SELECT task_id
                 FROM enterpriseops_workflow.dispatch_outbox
                WHERE tenant_id = %s AND environment = %s AND run_id = %s
                  AND submitted_at IS NULL AND completed_at IS NULL
                ORDER BY enqueued_at, task_id
                LIMIT %s""",
            (*scope.key, limit),
        ).fetchall()

    for task_id, in pending:
        delivery = DeliveryMessage(
            tenant_id=scope.tenant_id, environment=scope.environment, run_id=scope.run_id, task_id=task_id,
        )
        name = queue.submit(delivery)
        with scoped_transaction(connection, scope):
            connection.execute(
                """UPDATE enterpriseops_workflow.dispatch_outbox
                      SET cloud_task_name = %s, submitted_at = statement_timestamp()
                    WHERE tenant_id = %s AND environment = %s AND run_id = %s AND task_id = %s
                      AND submitted_at IS NULL""",
                (name, *scope.key, task_id),
            )
    return len(pending)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--environment", required=True)
    parser.add_argument("--run-id", type=UUID, required=True)
    parser.add_argument("--limit", type=int, default=10)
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
        if not 1 <= args.limit <= 50:
            parser.error("The submission limit must be between 1 and 50.")
    except KeyError as error:
        parser.error(f"Set {error.args[0]} before starting the dispatcher.")
    except ValueError as error:
        parser.error(str(error))
    try:
        credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        with AuthorizedSession(credentials, max_refresh_attempts=0, refresh_timeout=5) as session:
            with psycopg.connect(dsn, connect_timeout=5, options="-c statement_timeout=5000") as connection:
                submitted = dispatch_pending(connection, scope, CloudTasksQueue(config, session), limit=args.limit)
    except QueueUnavailable as error:
        parser.exit(1, f"{error} Retry with the same queue and run.\n")
    except (GoogleAuthError, psycopg.Error):
        parser.exit(1, "The dispatcher could not confirm the batch. Retry with the same queue and run.\n")
    print(json.dumps({"submitted": submitted}))


if __name__ == "__main__":
    main()
