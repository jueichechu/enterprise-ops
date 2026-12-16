"""Advance a checkpointed incident review from the current authorized business state."""
import argparse
from datetime import datetime, timezone
from functools import wraps
from hashlib import sha256
import json
import os
import sys
import time
from typing import TypedDict
from urllib.parse import urlsplit
from uuid import UUID

from enterpriseops_shared.tracing import span, trace
from enterpriseops_incident.assigned_tool import MAX_STEPS, observe_tool
from enterpriseops_shared.cloud_identity import runtime_auth

import httpx
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from langsmith import tracing_context
import psycopg
from psycopg import sql
from psycopg.rows import dict_row


class HistoricalEvidence(TypedDict):
    method: str
    citations: list[dict[str, str]]


class IncidentState(TypedDict):
    status: str
    events: list[dict[str, str]]
    release_reference: str
    tool_observation: dict
    decisions: list[dict]
    history: HistoricalEvidence
    runbook_reference: str
    task_id: str


def event(state: IncidentState, status: str, reason: str) -> IncidentState:
    events = state["events"]
    if not events or (events[-1]["status"], events[-1]["reason"]) != (status, reason):
        events = [*events, {"status": status, "reason": reason, "at": datetime.now(timezone.utc).isoformat()}]
    return {**state, "status": status, "events": events}


def retrieve_history(client, path, change):
    with span("incident.retrieve_history", trace.SpanKind.CLIENT) as active:
        try:
            response = client.get(path + "/search", params={"q": change[:300], "method": "auto"})
        except httpx.RequestError:
            active.set_status(trace.StatusCode.ERROR)
            return {"method": "unavailable", "citations": []}
        if response.status_code in (404, 502, 503, 504):
            active.set_status(trace.StatusCode.ERROR)
            return {"method": "unavailable", "citations": []}
        hits = response.raise_for_status().json()
        method = response.headers["X-Retrieval-Method"]
        if method not in {"vector", "lexical"}:
            raise ValueError("Unexpected retrieval method.")
        active.set_attribute("retrieval.method", method)
        active.set_attribute("retrieval.result_count", len(hits))
        return {"method": method,
                "citations": [{"source_ref": hit["source_ref"], "source_version": hit["source_version"]} for hit in hits]}


def changed_fields(node):
    """LangGraph retains omitted channels. Rewriting them creates redundant checkpoint versions."""
    @wraps(node)
    def update(state):
        return {key: value for key, value in node(state).items() if key not in state or state[key] != value}
    return update


def decision_trace(client, path, fingerprint, result):
    """Restore display fields from the same scoped receipt reads required for authorization."""
    decisions = result.get("decisions")
    if not decisions and not result.get("tool_observation"):
        return result
    steps = decisions or [result["tool_observation"]]
    restored = []
    for step, item in enumerate(steps, 1):
        choice = client.get(path + "/tool-choice/" + fingerprint, params={"step": step}).raise_for_status().json()
        if (choice["call_id"] != item["call_id"] or choice["selected_tool"] != item["selected_tool"]
                or choice["step"] != step or choice["decision_limit"] != item.get("decision_limit", 1)):
            raise ValueError("Tool assignment changed before delivery.")
        restored.append({**item, "step": step, "provider": choice["provider"], "usage": choice["usage"]})
    if not decisions:  # Original single-read checkpoint, kept in its original format.
        return result
    return {**result, "decisions": restored, "tool_observation": restored[0]}


def incident_graph(client, path, fingerprint, saver):
    prune = os.getenv("ENTERPRISEOPS_PRUNE_STATE", "1") != "0"

    def observe(state):
        view = client.get(path).raise_for_status().json()
        if view["fingerprint"] != fingerprint:
            return event(state, "escalated", "proposal_replaced")
        delivery = view["delivery"]
        decision = view["decision"]
        if decision and decision["decision"] == "approved" and decision.get("task_id"):
            state = dict(state, task_id=decision["task_id"])
            if state["status"] != "awaiting_worker":
                state = event(state, "awaiting_worker", "approval_recorded")
        if delivery and delivery["outcome"] == "verified":
            verification = delivery["verification"] or {}
            if (decision and decision["decision"] == "approved" and decision["task_id"]
                    and verification.get("healthy") is True and
                    verification.get("observed_release") == view["proposal"]["rollback_release"] and
                    verification.get("observed_revision") == view["proposal"]["expected_revision"] + 1):
                return event(state, "resolved", "simulator_recovery_verified")
            return event(state, "escalated", "verification_inconsistent")
        if delivery and delivery["outcome"] not in {"processing", "queued"}:
            return event(state, "escalated", delivery.get("reason_code") or delivery["outcome"])
        if decision:
            if decision["decision"] == "rejected" or decision["revoked_at"]:
                return event(state, "stopped", "decision_rejected_or_revoked")
            return event(state, "awaiting_worker", "approval_recorded")
        if datetime.fromisoformat(view["proposal"]["expires_at"]) <= datetime.now(timezone.utc):
            return event(state, "escalated", "proposal_expired")
        if view.get("runbook_block"):
            return event(state, "escalated", "runbook_verification_failed")
        if view.get("release_evidence_blocked"):
            return event(state, "escalated", "release_verification_failed")
        steps = state.get("decisions", [])
        if steps:
            last = steps[-1]
            if last["decision_limit"] > 1 and last["selected_tool"] != "request_review":
                return {"status": "decide"}
        elif os.getenv("ENTERPRISEOPS_INCIDENT_TOOL_CHOICE") == "1" and "tool_observation" not in state:
            return {"status": "decide"}
        return {"status": "collect_evidence"}

    def decide(state):
        steps = state.get("decisions", [])
        step = len(steps) + 1
        if step > MAX_STEPS or (steps and step > steps[0]["decision_limit"]):
            return event(state, "escalated", "decision_limit_reached")
        with span("incident.decision", trace.SpanKind.CLIENT) as active:
            active.set_attribute("incident.step", step)
            try:
                action = observe_tool(client, path, fingerprint, step)
            except httpx.HTTPStatusError as error:
                if error.response.status_code != 409:
                    raise
                return event(state, "escalated", "decision_precondition_failed")
            active.set_attribute("incident.action", action["selected_tool"] or "unavailable")
            active.set_attribute("incident.tokens", (action["usage"] or {}).get("totalTokenCount", 0))
            active.set_attribute("incident.call_id", action["call_id"])
        if "history" in action:
            state = dict(state, history=action.pop("history"))
        if prune:
            # Keep evidence pins, verification outcomes and IDs for resume. Usage stays in the API ledger.
            action = {k: v for k, v in action.items() if k not in ("provider", "usage", "step")}
        state = dict(state, decisions=[*steps, action])
        if not prune and not steps:
            state["tool_observation"] = action  # Retain the original trace field.
        if action.get("reason"):
            return event(state, "escalated", action["reason"])
        if action["selected_tool"] == "escalate":
            return event(state, "escalated", "model_requested_escalation")
        if action["selected_tool"] == "request_review":
            verified = {item["selected_tool"] for item in steps if item.get("verified")}
            if not {"read_release", "read_runbook"} <= verified:
                return event(state, "escalated", "insufficient_evidence")
        elif not action.get("verified"):
            return event(state, "escalated", "selected_evidence_unverified")
        return dict(state, status="observe")

    def collect_evidence(state):
        release_response = client.get(path + "/release-evidence")
        if release_response.status_code == 503:
            return event(state, "escalated", "release_verification_unavailable")
        release = release_response.raise_for_status().json()
        if not release or release["proposal_fingerprint"] != fingerprint:
            return event(state, "escalated", "release_missing_or_changed")
        reads = state.get("decisions") or [state.get("tool_observation", {})]
        if "history" not in state and reads[0].get("decision_limit", 1) == 1:
            state = dict(state, history=retrieve_history(client, path, release["evidence"]["detail"]["change"]))
        book_response = client.get(path + "/runbook")
        if book_response.status_code in (404, 409, 503):
            return event(state, "escalated", "runbook_missing_or_changed")
        book = book_response.raise_for_status().json()
        current = client.get(path).raise_for_status().json()
        if (not book or current["fingerprint"] != fingerprint or book["proposal_fingerprint"] != fingerprint
                or book["evidence_reference"] not in current["proposal"]["evidence_refs"]):
            return event(state, "escalated", "runbook_missing_or_changed")
        if any(item.get("reference") and item["reference"] not in current["proposal"]["evidence_refs"]
               for item in reads):
            return event(state, "escalated", "selected_evidence_unverified")
        if current["decision"]:
            return dict(state, status="observe")
        ready = event(state, "awaiting_review", "deployment_and_runbook_verified")
        ready["release_reference"] = release["evidence"]["sourceRecordId"]
        ready["runbook_reference"] = book["evidence_reference"]
        return ready

    def await_change(state):
        interrupt({"status": state["status"]})
        return {}

    graph = StateGraph(IncidentState)
    for node in (observe, decide, collect_evidence):
        graph.add_node(node.__name__, changed_fields(node) if prune else node)
    graph.add_node("await_change", await_change)
    graph.add_edge(START, "observe")
    def next_node(state):
        if state["status"] in ("collect_evidence", "observe", "decide"):
            return state["status"]
        if state["status"] in ("awaiting_review", "awaiting_worker"):
            return "await_change"
        return END

    graph.add_conditional_edges("observe", next_node)
    graph.add_conditional_edges("decide", next_node)
    graph.add_conditional_edges("collect_evidence", next_node)
    graph.add_edge("await_change", "observe")
    return graph.compile(checkpointer=saver)


def validate_origin(origin):
    url = urlsplit(origin)
    if (url.username or url.password or url.query or url.fragment or url.path not in ("", "/")
            or not url.hostname or not (url.scheme == "https" or
            (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}))):
        raise ValueError("Configure an HTTPS API origin or loopback development origin.")


def advance(origin, token, dsn, run_id, action_id, operation_id=None, *, child_id=None, inspect_only=False):
    validate_origin(origin)
    path = f"/v1/approval-runs/{run_id}/proposals/{action_id}"
    with httpx.Client(base_url=origin, auth=runtime_auth(origin), headers={"Authorization": f"Bearer {token}"},
                      follow_redirects=False, trust_env=False, timeout=8) as client:
        # Authenticate even on terminal replay. Derive the checkpoint scope from the API.
        view = client.get(path).raise_for_status().json()
        scope = [origin.rstrip("/"), view["tenant_id"], view["environment"], str(run_id), str(action_id), view["fingerprint"]]
        thread = sha256(json.dumps(scope).encode()).hexdigest()
        def delegation():
            if child_id:
                return client.get(f"/v1/approval-runs/{run_id}/incident-delegations/{child_id}").raise_for_status().json()
            return client.post(path + "/incident-delegations", json={"operation_id": str(operation_id)}).raise_for_status().json()

        if operation_id:
            receipt = delegation()
            if (receipt["fingerprint"], receipt["run_id"], receipt["action_id"], receipt["operation_id"]) != (
                    view["fingerprint"], str(run_id), str(action_id), str(operation_id)):
                raise ValueError("Delegation scope changed.")
            thread = str(UUID(receipt["child_id"]))
        config = {"configurable": {"thread_id": thread}}
        with psycopg.connect(dsn, autocommit=True, prepare_threshold=0, row_factory=dict_row) as conn:
            conn.execute("SET lock_timeout = '5s'")
            conn.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (thread,))
            graph = incident_graph(client, path, view["fingerprint"], PostgresSaver(conn))
            previous = graph.get_state(config)
            if not inspect_only and not previous.values:
                graph.invoke({"status": "started", "events": []}, config)
            elif not inspect_only and previous.next:
                resume = Command(resume=True) if any(task.interrupts for task in previous.tasks) else None
                graph.invoke(resume, config)
            result = graph.get_state(config).values or {"status": "submitted", "events": []}
            if inspect_only and result["status"] in {"started", "observe", "decide", "collect_evidence"}:
                # A failed turn can leave a valid intermediate checkpoint. GetTask must not advance it.
                result = {"status": "submitted", "events": []}
            history = result.get("history")
            if history and history["citations"]:
                visible = client.post(path + "/search/citations", json=history["citations"]).raise_for_status().json()
                result = dict(result, history={**history, "citations": visible})
            result = decision_trace(client, path, view["fingerprint"], result)
            if os.getenv("ENTERPRISEOPS_EVIDENCE_SUMMARIES") == "1" and result.get("release_reference"):
                method = "POST" if not inspect_only and result["status"] == "awaiting_review" else "GET"
                try:
                    advisory = client.request(method, path + "/evidence-summary/" + view["fingerprint"])
                    if advisory.status_code == 200:
                        result = dict(result, evidence_summary=advisory.json())
                except (httpx.RequestError, ValueError):
                    pass  # An advisory call cannot determine the workflow outcome.
            current = client.get(path).raise_for_status().json()
            if current["fingerprint"] != view["fingerprint"]:
                raise ValueError("Proposal changed; advance the current version.")
            if operation_id:
                final = delegation()
                if final != receipt:
                    raise ValueError("Delegation changed before result delivery.")
            return {**({"operation_id": str(operation_id)} if operation_id else {}), "trace_id": thread, "run_id": str(run_id), "action_id": str(action_id),
                    "fingerprint": view["fingerprint"], **result}


def initialize_checkpoints(dsn, database, runtime_role):
    if bool(database) != bool(runtime_role):
        raise ValueError("Specify both the checkpoint database and runtime role.")
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as conn:
        conn.execute("SET lock_timeout = '15s'")
        if database:
            conn.execute("SET search_path = public")
        # A waiting transaction can block CREATE INDEX CONCURRENTLY in the active migration.
        deadline = time.monotonic() + 30
        while not conn.execute("SELECT pg_try_advisory_lock(hashtext('enterpriseops.checkpoint.setup')) AS acquired").fetchone()["acquired"]:
            if time.monotonic() >= deadline:
                raise ValueError("Checkpoint initialization is already running.")
            time.sleep(0.25)
        if database:
            allowed = conn.execute("""
                SELECT current_database() = %s AND current_user <> rolname
                    AND rolcanlogin AND NOT rolsuper AND NOT rolcreaterole AND NOT rolcreatedb
                    AND NOT rolreplication AND NOT rolbypassrls
                    AND NOT has_schema_privilege(oid, 'public', 'CREATE')
                    AND NOT EXISTS (SELECT 1 FROM pg_auth_members WHERE member = pg_roles.oid)
                    AND to_regnamespace('enterpriseops_workflow') IS NULL AS ok
                FROM pg_roles WHERE rolname = %s
            """, (database, runtime_role)).fetchone()
            if not allowed or not allowed["ok"]:
                raise ValueError("Checkpoint database or runtime role does not match setup scope.")
        PostgresSaver(conn).setup()
        if database:
            conn.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(sql.Identifier(runtime_role)))
            conn.execute(sql.SQL("GRANT SELECT, INSERT, UPDATE ON checkpoints, checkpoint_blobs, "
                                 "checkpoint_writes TO {}").format(sql.Identifier(runtime_role)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["setup", "advance", "watch"])
    parser.add_argument("--run-id", type=UUID)
    parser.add_argument("--action-id", type=UUID)
    parser.add_argument("--operation-id", type=UUID, help="Use the authorized supervisor delegation")
    parser.add_argument("--database", help="Expected dedicated checkpoint database for managed setup")
    parser.add_argument("--runtime-role", help="Existing checkpoint writer login for managed setup")
    args = parser.parse_args()
    if args.command != "setup" and (args.database or args.runtime_role):
        parser.error("--database and --runtime-role apply only to setup")
    try:
        dsn = os.environ["ENTERPRISEOPS_INCIDENT_CHECKPOINT_DSN"]
        if args.command == "setup":
            initialize_checkpoints(dsn, args.database, args.runtime_role)
            return
        if not args.run_id or not args.action_id:
            parser.error("advance requires --run-id and --action-id")
        previous = None
        while True:
            result = advance(os.environ["ENTERPRISEOPS_API_URL"], os.environ["ENTERPRISEOPS_REVIEW_TOKEN"],
                             dsn, args.run_id, args.action_id, args.operation_id)
            if result != previous:
                print(json.dumps(result), flush=True)
            if args.command != "watch" or result["status"] not in ("awaiting_review", "awaiting_worker"):
                break
            previous = result
            time.sleep(3)
    except httpx.HTTPStatusError as error:
        sys.exit(f"Incident API returned HTTP {error.response.status_code}.")
    except (httpx.RequestError, psycopg.Error, KeyError, ValueError):
        if args.command == "setup":
            sys.exit("Could not initialize incident checkpoints. Check the database, role and migration access.")
        sys.exit("Could not advance the authorized incident. Check API access and checkpoint configuration.")


if __name__ == "__main__":
    with tracing_context(enabled=False):
        main()
