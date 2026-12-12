"""Delegate a bounded incident observation to the isolated incident specialist."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import signal
import sys
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from google.adk.agents import BaseAgent
from google.adk.events import Event
from google.adk.runners import InMemoryRunner
from google.genai import types
import httpx

from workflow_tracing import configure, span, trace, transport_headers


def validate_origin(origin):
    url = urlsplit(origin)
    if (not url.hostname or url.username or url.password or url.query or url.fragment or url.path not in ("", "/")
            or not (url.scheme == "https" or url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1"))):
        raise ValueError("Invalid API origin.")


def outbound_auth(origin):
    if "ENTERPRISEOPS_RUNTIME_AUTH" in os.environ:
        from cloud_identity import runtime_auth
        return runtime_auth(origin)
    return None


async def remote_observation(origin, receipt, token):
    validate_origin(origin)
    path = f"/runs/{receipt['run_id']}/a2a"
    headers = {"Authorization": f"Bearer {token}", "X-EnterpriseOps-Service": os.environ["ENTERPRISEOPS_SPECIALIST_KEY"],
               "A2A-Version": "1.0"}
    async with httpx.AsyncClient(base_url=origin, auth=outbound_auth(origin), headers=headers, trust_env=False, follow_redirects=False,
                                 timeout=45) as client:
        async def rpc(method, params):
            rpc_id = str(uuid4())
            with span("specialist.send" if method == "SendMessage" else "specialist.recover", trace.SpanKind.CLIENT):
                response = await client.post(path, headers=transport_headers(), json={"jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params})
                envelope = response.raise_for_status().json()
                if envelope.get("id") != rpc_id or envelope.get("jsonrpc") != "2.0" or "result" not in envelope:
                    raise ValueError("Invalid specialist response.")
                return envelope["result"]

        try:
            response = await rpc("SendMessage", {"message": {
                "role": "ROLE_USER", "messageId": str(uuid4()), "contextId": receipt["run_id"],
                "metadata": {"childId": receipt["child_id"]}, "parts": [{"text": "advance"}],
            }})
            task = response["task"]
        except (httpx.ReadError, httpx.ReadTimeout, httpx.RemoteProtocolError):
            task = await rpc("GetTask", {"id": receipt["child_id"]})
        if (task["id"], task["contextId"]) != (receipt["child_id"], receipt["run_id"]):
            raise ValueError("Specialist task scope mismatch.")
        artifact, = task["artifacts"]
        part, = artifact["parts"]
        if artifact["artifactId"] != task["id"] or artifact["name"] != "incident_trace":
            raise ValueError("Unexpected specialist artifact.")
        states = {"submitted": "TASK_STATE_SUBMITTED", "awaiting_review": "TASK_STATE_INPUT_REQUIRED",
                  "awaiting_worker": "TASK_STATE_WORKING", "resolved": "TASK_STATE_COMPLETED",
                  "escalated": "TASK_STATE_FAILED", "stopped": "TASK_STATE_REJECTED"}
        trace_status = part["data"]["status"]
        if trace_status not in states or task["status"]["state"] != states[trace_status]:
            raise ValueError("Specialist task and trace disagree.")
        if trace_status == "submitted":
            raise ValueError("Child result pending. Retry with the same operation ID.")
        return part["data"]


async def delegate(runtime_python, run_id, action_id, operation_id, specialist_url=None, *, token=None):
    origin = os.environ["ENTERPRISEOPS_API_URL"]
    validate_origin(origin)
    if token is None:
        token = os.environ["ENTERPRISEOPS_REVIEW_TOKEN"]
    path = f"/v1/approval-runs/{run_id}/proposals/{action_id}/incident-delegations"
    payload = {"operation_id": str(operation_id)}
    async with httpx.AsyncClient(base_url=origin, auth=outbound_auth(origin), headers={"Authorization": f"Bearer {token}"},
                                 timeout=8, trust_env=False, follow_redirects=False) as api:
        receipt = (await api.post(path, json=payload)).raise_for_status().json()
        if (receipt["run_id"], receipt["action_id"], receipt["operation_id"]) != (str(run_id), str(action_id), str(operation_id)):
            raise ValueError("Delegation receipt scope mismatch.")
        if specialist_url:
            result = await remote_observation(specialist_url, receipt, token)
        else:
            child_env = {key: os.environ[key] for key in ("PATH", "HOME", "ENTERPRISEOPS_API_URL",
                         "ENTERPRISEOPS_REVIEW_TOKEN", "ENTERPRISEOPS_INCIDENT_CHECKPOINT_DSN")}
            for setting in ("ENTERPRISEOPS_RUNTIME_AUTH", "ENTERPRISEOPS_INCIDENT_TOOL_CHOICE"):
                if setting in os.environ:
                    child_env[setting] = os.environ[setting]
            program = Path(__file__).resolve().parents[1] / "incident" / "incident_runtime.py"
            child = await asyncio.create_subprocess_exec(
                runtime_python, str(program), "advance", "--run-id", str(run_id), "--action-id", str(action_id),
                "--operation-id", str(operation_id), env=child_env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            try:
                output, _ = await asyncio.wait_for(child.communicate(), timeout=45)
            finally:
                if child.returncode is None:
                    child.kill()
                    await child.wait()
            if child.returncode:
                raise ValueError("Child operation incomplete. Retry the same operation ID.")
            result = json.loads(output)
        if result["trace_id"] != receipt["child_id"] or any(
            result[key] != receipt[key] for key in ("operation_id", "run_id", "action_id", "fingerprint")
        ):
            raise ValueError("Incident result does not match the delegated operation.")
        if result["status"] == "resolved":
            proposal_path = path.removesuffix("/incident-delegations")
            view = (await api.get(proposal_path)).raise_for_status().json()
            decision = view.get("decision") or {}
            delivery = view.get("delivery") or {}
            verification = delivery.get("verification") or {}
            if (view["fingerprint"] != receipt["fingerprint"] or decision.get("decision") != "approved"
                    or not result.get("task_id") or result["task_id"] != decision.get("task_id")
                    or delivery.get("outcome") != "verified" or verification.get("healthy") is not True
                    or verification.get("observed_release") != view["proposal"]["rollback_release"]
                    or verification.get("observed_revision") != view["proposal"]["expected_revision"] + 1):
                raise ValueError("Incident recovery lacks a matching verified delivery.")
        if (await api.post(path, json=payload)).raise_for_status().json() != receipt:
            raise ValueError("Delegation changed before delivery.")
        return result


async def run(args, *, token=None):
    async def observe():
        return await delegate(args.runtime_python, args.run_id, args.action_id, args.operation_id, args.specialist_url, token=token)

    return await run_delegation("incident_supervisor", args.operation_id, "Advance assigned incident", observe)


async def run_delegation(agent_name, operation_id, instruction, operation):
    class Supervisor(BaseAgent):
        async def _run_async_impl(self, ctx):
            result = await operation()
            yield Event(invocation_id=ctx.invocation_id, author=self.name,
                        content=types.Content(role="model", parts=[types.Part(text=json.dumps(result))]))

    runner = InMemoryRunner(agent=Supervisor(name=agent_name), app_name="enterpriseops")
    try:
        session = await runner.session_service.create_session(app_name="enterpriseops", user_id=str(operation_id))
        async for event in runner.run_async(user_id=session.user_id, session_id=session.id,
                new_message=types.Content(role="user", parts=[types.Part(text=instruction)])):
            if event.author == agent_name and event.content:
                return json.loads(event.content.parts[0].text)
        raise ValueError("Supervisor returned no result.")
    finally:
        await runner.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("advance", "watch"))
    transport = parser.add_mutually_exclusive_group(required=True)
    transport.add_argument("--runtime-python", type=Path)
    transport.add_argument("--specialist-url")
    for name in ("run-id", "action-id", "operation-id"):
        parser.add_argument("--" + name, required=True, type=UUID)
    args = parser.parse_args()
    configure("enterpriseops-supervisor")

    async def execute():
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)
        previous = None
        while True:
            with span("supervisor.incident") as active:
                result = await run(args)
                active.set_attribute("workflow.run_id", str(args.run_id))
                active.set_attribute("workflow.operation_id", str(args.operation_id))
            if result != previous:
                print(json.dumps(result), flush=True)
            if args.mode == "advance" or result["status"] not in {"awaiting_review", "awaiting_worker"}:
                return
            previous = result
            await asyncio.sleep(3)

    try:
        asyncio.run(execute())
    except asyncio.CancelledError:
        return
    except httpx.HTTPStatusError as error:
        sys.exit(f"Incident API returned HTTP {error.response.status_code}.")
    except (KeyError, ValueError, TimeoutError, httpx.RequestError, OSError):
        sys.exit("Supervisor could not complete the incident observation. Retry the same operation ID.")


if __name__ == "__main__":
    main()
