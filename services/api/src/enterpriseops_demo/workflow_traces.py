"""Receive OTLP/HTTP on loopback for the disposable incident evaluation."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
from statistics import median
from threading import Thread
from uuid import UUID


def project(batch):
    records = []
    for group in batch.resource_spans:
        attrs = {a.key: a.value.string_value for a in group.resource.attributes}
        if set(attrs) != {"service.name"} or attrs["service.name"] not in {"enterpriseops-supervisor", "enterpriseops-incident"}:
            raise ValueError("Unexpected resource attributes.")
        for scope in group.scope_spans:
            if scope.scope.name != "enterpriseops.workflow" or scope.scope.attributes:
                raise ValueError("Unexpected instrumentation scope.")
            for item in scope.spans:
                if (item.events or item.links or item.trace_state or item.status.message or
                        item.name not in {"supervisor.incident", "specialist.send", "specialist.recover",
                                          "incident.observe", "incident.recover", "incident.retrieve_history",
                                          "supervisor.readiness", "readiness.review"}):
                    raise ValueError("Unexpected span content.")
                fields = {}
                for attr in item.attributes:
                    if attr.key in {"workflow.operation_id", "workflow.run_id"}:
                        fields[attr.key] = str(UUID(attr.value.string_value))
                    elif attr.key == "retrieval.method" and attr.value.string_value in {"lexical", "vector"}:
                        fields[attr.key] = attr.value.string_value
                    elif attr.key == "retrieval.result_count" and attr.value.WhichOneof("value") == "int_value" and 0 <= attr.value.int_value <= 5:
                        fields[attr.key] = attr.value.int_value
                    else:
                        raise ValueError("Unexpected span attribute.")
                records.append({"service": attrs["service.name"], "name": item.name, "trace_id": item.trace_id.hex(),
                                "span_id": item.span_id.hex(), "parent": item.parent_span_id.hex(),
                                "start_ns": item.start_time_unix_nano, "end_ns": item.end_time_unix_nano,
                                "status": item.status.code, "attributes": fields})
    return records


@contextmanager
def collector():
    from google.protobuf.message import DecodeError
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    records = []
    invalid = []

    class Receiver(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if self.path != "/v1/traces" or not 0 < size <= 1024 * 1024:
                    raise ValueError
                batch = project(ExportTraceServiceRequest.FromString(self.rfile.read(size)))
                if len(records) + len(batch) > 4096:
                    raise ValueError
                records.extend(batch)
            except (ValueError, DecodeError):
                invalid.append(True)
                self.send_error(400)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/x-protobuf")
            self.send_header("Content-Length", "0")
            self.end_headers()

    with HTTPServer(("127.0.0.1", 0), Receiver) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1/traces", records
        finally:
            server.shutdown()
            thread.join()
    if invalid:
        raise ValueError("Collector rejected unexpected telemetry.")


def save_traces(path: Path, records, expected_calls):
    parents = {"specialist.send": "supervisor.incident", "specialist.recover": "supervisor.incident",
               "incident.observe": "specialist.send", "incident.recover": "specialist.recover",
               "incident.retrieve_history": "incident.observe"}
    index = {(s["trace_id"], s["span_id"]): s for s in records}
    if len(index) != len(records):
        raise ValueError("Duplicate spans.")
    roots = {}
    retrieved = set()
    for s in records:
        if s["end_ns"] < s["start_ns"]:
            raise ValueError("Invalid span timing.")
        if s["parent"]:
            p = index.get((s["trace_id"], s["parent"]))
            if not p or p["name"] != parents.get(s["name"]):
                raise ValueError("Broken cross-service trace.")
            if s["name"] == "incident.retrieve_history":
                retrieved.add(s["trace_id"])
        elif s["name"] == "supervisor.incident" and s["trace_id"] not in roots:
            roots[s["trace_id"]] = s
        else:
            raise ValueError("Unexpected root span.")
    actual = {}
    for root in roots.values():
        key = (root["attributes"]["workflow.run_id"], root["attributes"]["workflow.operation_id"])
        actual[key] = actual.get(key, 0) + 1
    if actual != expected_calls or any(not {"supervisor.incident", "specialist.send", "incident.observe"} <=
                                       {s["name"] for s in records if s["trace_id"] == tid} for tid in roots):
        raise ValueError("Missing observation spans.")
    retrieved_operations = {(roots[t]["attributes"]["workflow.run_id"], roots[t]["attributes"]["workflow.operation_id"])
                            for t in retrieved}
    if retrieved_operations != set(expected_calls):
        raise ValueError("Missing retrieval spans.")
    timings = {}
    for name in sorted({s["name"] for s in records}):
        elapsed = [(s["end_ns"] - s["start_ns"]) / 1_000_000 for s in records if s["name"] == name]
        timings[name] = {"count": len(elapsed), "median_ms": round(median(elapsed), 3), "max_ms": round(max(elapsed), 3)}
    path.write_text(json.dumps({"timings": timings, "source": "local synthetic evaluation", "observations": len(roots),
                                "model_tokens": None, "inference_cost": None,
                                "spans": sorted(records, key=lambda s: s["start_ns"])}, indent=2) + "\n")
