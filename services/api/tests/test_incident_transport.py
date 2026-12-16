"""Opt-in integration check for the separately installed supervisor and specialist."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import sys
import subprocess
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest
from uuid import uuid4

import psycopg
import requests
from psycopg.conninfo import make_conninfo

from enterpriseops_api.simulation.seed import seed
from enterpriseops_demo.__main__ import API, free_port, provision, serve, temporary_database
from enterpriseops_evals.workflow_traces import collector
from enterpriseops_demo.incident_graph import initialize, run_command, specialist_service


@contextmanager
def lose_first_reply(target, *, lost_results=None):
    methods = []

    class DropReply(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            method = json.loads(body)["method"] if body else self.path
            reply = requests.post(target + self.path, data=body, timeout=30, headers={
                name: self.headers[name] for name in ("Authorization", "X-EnterpriseOps-Service", "A2A-Version", "Content-Type", "traceparent") if name in self.headers
            })
            methods.append(method)
            if len(methods) == 1:
                if lost_results is not None:
                    lost_results.append(reply.json())
                self.connection.shutdown(socket.SHUT_RDWR)
                self.close_connection = True
                return
            self.send_response(reply.status_code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(reply.content)

    with ThreadingHTTPServer(("127.0.0.1", 0), DropReply) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", methods
        finally:
            server.shutdown()
            thread.join()


@unittest.skipUnless(os.getenv("EOPS_TEST_RUNTIME") and os.getenv("EOPS_TEST_SUPERVISOR"), "requires isolated runtime environments")
class TransportTest(unittest.TestCase):
    def test_lost_reply_restart_and_scope(self):
        with TemporaryDirectory(dir="/tmp") as temp, temporary_database(Path(temp)) as dsn:
            run, foreign = provision(dsn)
            ledger = Path(temp) / "ledger.sqlite3"
            seed(ledger)
            port = free_port()
            origin = f"http://127.0.0.1:{port}"
            cli, env = initialize(os.environ["EOPS_TEST_RUNTIME"], API.parent / "incident" / "incident_runtime.py", origin, dsn)
            api_env = env | {"ENTERPRISEOPS_APPROVALS_DSN": dsn("demo_review"), "ENTERPRISEOPS_EVIDENCE_DB": str(ledger)}
            with serve([sys.executable, "-m", "uvicorn", "enterpriseops_demo.runbooks:create_app", "--factory",
                        "--port", str(port), "--no-access-log"], API, api_env, origin + "/health", Event()):
                trace_endpoint, records = self.enterContext(collector()) if os.getenv("EOPS_TEST_TRACE") else (None, [])
                traced_env = env | {"ENTERPRISEOPS_TRACE_ENDPOINT": trace_endpoint} if trace_endpoint else env
                with specialist_service(cli, traced_env) as (url, key), lose_first_reply(url) as (proxy, methods):
                    command, caller = run_command(cli, traced_env, run, dsn, "advance", os.environ["EOPS_TEST_SUPERVISOR"], (proxy, key))
                    self.assertNotIn("ENTERPRISEOPS_INCIDENT_CHECKPOINT_DSN", caller)
                    trace = json.loads(subprocess.check_output(command, env=caller, timeout=45))
                    self.assertEqual(methods, ["SendMessage", "GetTask"])
                    self.assertEqual(trace["status"], "awaiting_review")
                if trace_endpoint:
                    by_name = {s["name"]: s for s in records}
                    self.assertEqual(len(by_name), 6)
                    self.assertEqual({s["trace_id"] for s in records}, {by_name["supervisor.incident"]["trace_id"]})
                    self.assertEqual(by_name["specialist.send"]["status"], 2)
                    self.assertEqual(by_name["incident.recover"]["parent"], by_name["specialist.recover"]["span_id"])
                    self.assertEqual(by_name["specialist.recover"]["parent"], by_name["supervisor.incident"]["span_id"])
                owner = make_conninfo(dsn("demo_checkpoint_owner"), dbname="incident_checkpoints")
                subprocess.run([*cli, "setup", "--database", "incident_checkpoints", "--runtime-role", "demo_graph"],
                               env=env | {"ENTERPRISEOPS_INCIDENT_CHECKPOINT_DSN": owner}, check=True, timeout=30)
                with specialist_service(cli, env) as (url, key):
                    endpoint = f"{url}/runs/{run.scope.run_id}/a2a"
                    get = {"jsonrpc": "2.0", "id": str(uuid4()), "method": "GetTask", "params": {"id": trace["trace_id"]}}
                    headers = {"Authorization": "Bearer " + caller["ENTERPRISEOPS_REVIEW_TOKEN"], "X-EnterpriseOps-Service": key,
                               "A2A-Version": "1.0"}
                    recovered = requests.post(endpoint, headers=headers, json=get, timeout=15).json()["result"]
                    self.assertEqual(recovered["artifacts"][0]["parts"][0]["data"], trace)
                    for bad in ({"Authorization": "Bearer invalid"}, {"X-EnterpriseOps-Service": "invalid"}):
                        self.assertEqual(requests.post(endpoint, headers=headers | bad, json=get, timeout=5).status_code, 401)
                    _, other = run_command(cli, env, foreign, dsn, "advance", os.environ["EOPS_TEST_SUPERVISOR"], (url, key))
                    other_headers = headers | {"Authorization": "Bearer " + other["ENTERPRISEOPS_REVIEW_TOKEN"]}
                    denied = requests.post(endpoint.replace(str(run.scope.run_id), str(foreign.scope.run_id)),
                                           headers=other_headers, json=get, timeout=5)
                    self.assertEqual(denied.status_code, 404)
                    self.assertNotIn(trace["fingerprint"], denied.text)
                    port = free_port()
                    supervisor = f"http://127.0.0.1:{port}"
                    supervisor_env = {k: v for k, v in env.items() if k != "ENTERPRISEOPS_INCIDENT_CHECKPOINT_DSN"}
                    supervisor_env.update(ENTERPRISEOPS_SPECIALIST_URL=url, ENTERPRISEOPS_SPECIALIST_KEY=key)
                    with serve([os.environ["EOPS_TEST_SUPERVISOR"], "-m", "uvicorn", "service:from_environment",
                                "--factory", "--port", str(port), "--no-access-log"], API.parent / "supervisor",
                               supervisor_env, supervisor + "/health", Event()):
                        observation = f"{supervisor}/runs/{run.scope.run_id}/actions/{run.action_id}/observations/{trace['operation_id']}"
                        self.assertEqual(requests.post(observation, timeout=5).status_code, 401)
                        self.assertEqual(requests.post(observation, headers=other_headers, timeout=10).status_code, 401)
                        replay = requests.post(observation, headers={"Authorization": headers["Authorization"]}, timeout=30)
                        self.assertEqual(replay.status_code, 200, replay.text)
                        self.assertEqual(replay.json(), trace)
                        self.assertEqual(replay.headers["Cache-Control"], "no-store")
                        lost_results = []
                        with lose_first_reply(supervisor, lost_results=lost_results) as (interrupted, attempts):
                            cmd, scoped = run_command(cli, env, run, dsn, "advance", supervisor_url=interrupted)
                            self.assertEqual({k for k in scoped if k.startswith("ENTERPRISEOPS_")},
                                             {"ENTERPRISEOPS_SUPERVISOR_URL", "ENTERPRISEOPS_REVIEW_TOKEN"})
                            result = json.loads(subprocess.check_output(cmd, env=scoped, timeout=45))
                            operation = f"/runs/{run.scope.run_id}/actions/{run.action_id}/observations/{cmd[-1]}"
                            self.assertEqual(attempts, [operation, operation])
                            self.assertEqual(lost_results, [result])
                            self.assertEqual(result["operation_id"], cmd[-1])
                            self.assertEqual(result["status"], "awaiting_review")
                            resumed = subprocess.check_output(cmd, env=scoped, timeout=30)
                            self.assertEqual(result, json.loads(resumed))
                            denied = subprocess.run(cmd, env=scoped | {"ENTERPRISEOPS_REVIEW_TOKEN":
                                other["ENTERPRISEOPS_REVIEW_TOKEN"]}, capture_output=True, timeout=15)
                            self.assertNotEqual(denied.returncode, 0)
                            self.assertEqual(denied.stdout, b"")
                            self.assertIn(b"401", denied.stderr)
                            self.assertEqual(attempts, [operation] * 4)
                        citations = trace["history"]["citations"]
                        self.assertGreaterEqual(len(citations), 2)
                        with psycopg.connect(dsn("demo_admin")) as admin:
                            admin.execute("""UPDATE enterpriseops_workflow.investigation_sources SET source_version=%s
                                WHERE run_id=%s AND source_ref=%s""", ("0"*64, run.scope.run_id, citations[0]["source_ref"]))
                            admin.execute("""DELETE FROM enterpriseops_workflow.investigation_sources
                                WHERE run_id=%s AND source_ref=%s""", (run.scope.run_id, citations[1]["source_ref"]))
                        replay = requests.post(endpoint, headers=headers, json=get, timeout=15)
                        replay.raise_for_status()
                        artifact = replay.json()["result"]["artifacts"][0]["parts"][0]["data"]
                        self.assertEqual(artifact["history"]["citations"], citations[2:])
                        self.assertEqual(artifact["trace_id"], trace["trace_id"])
