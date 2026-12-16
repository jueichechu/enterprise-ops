"""Observe an assigned incident through its private supervisor."""
import argparse
import json
import os
import re
import sys
import time
from uuid import UUID

import httpx

from enterpriseops_shared.cloud_identity import runtime_auth


def observe(client, run_id, action_id, operation_id):
    scope = dict(run_id=str(run_id), action_id=str(action_id), operation_id=str(operation_id))
    path = f"/runs/{run_id}/actions/{action_id}/observations/{operation_id}"
    for attempt in range(2):
        try:
            response = client.post(path)
        except httpx.TransportError:
            if attempt:
                raise
            continue
        if attempt == 0 and response.status_code in (502, 503, 504):
            time.sleep(1)
            continue
        trace = response.raise_for_status().json()
        if not isinstance(trace, dict) or any(trace.get(key) != value for key, value in scope.items()):
            raise ValueError("Observation scope mismatch.")
        UUID(trace["trace_id"])
        if trace["status"] not in {"awaiting_review", "awaiting_worker", "resolved", "escalated", "stopped"}:
            raise ValueError("Unexpected observation status.")
        return trace


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("advance", "watch"))
    for name in ("run-id", "action-id", "operation-id"):
        parser.add_argument("--" + name, required=True, type=UUID)
    args = parser.parse_args()
    try:
        url = httpx.URL(os.environ["ENTERPRISEOPS_SUPERVISOR_URL"])
        loopback = url.scheme == "http" and url.host in {"localhost", "127.0.0.1", "::1"}
        if not url.host or url.userinfo or url.raw_path != b"/" or url.fragment or not (loopback or url.scheme == "https"):
            raise ValueError("Invalid supervisor origin.")
        auth = runtime_auth(str(url))
        token = os.environ["ENTERPRISEOPS_REVIEW_TOKEN"]
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
            raise ValueError("Invalid run session.")
        with httpx.Client(base_url=url, auth=auth, headers={"Authorization": "Bearer " + token},
                          timeout=55, trust_env=False, follow_redirects=False) as client:
            previous = None
            while True:
                trace = observe(client, args.run_id, args.action_id, args.operation_id)
                if trace != previous:
                    print(json.dumps(trace), flush=True)
                if args.mode == "advance" or trace["status"] not in {"awaiting_review", "awaiting_worker"}:
                    return
                previous = trace
                time.sleep(3)
    except httpx.HTTPStatusError as error:
        sys.exit(f"Supervisor returned HTTP {error.response.status_code}.")
    except (KeyError, TypeError, ValueError, httpx.RequestError):
        sys.exit("Could not confirm observation. Resume with the same operation ID.")


if __name__ == "__main__":
    main()
