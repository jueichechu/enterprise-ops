"""Export only measured summary timing, opaque receipt IDs and token counters to LangSmith US."""
import argparse
import json
from pathlib import Path
import sys
import time
from uuid import UUID

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest, ExportTraceServiceResponse,
)
import requests

from enterpriseops_demo.__main__ import SCENARIOS
from .measure_summaries import MODEL

HOST = "https://api.smith.langchain.com"


def encode(report):
    if report.get("complete") is False:
        raise ValueError("Incomplete comparisons cannot be exported.")
    model = report["model"]
    if model not in (MODEL, "fixture-v1"):
        raise ValueError("Unexpected model.")
    provider = report.get("provider", "synthetic" if model == "fixture-v1" else "vertex")
    if provider not in ("gemini", "vertex", "synthetic") or (provider == "synthetic") != (model == "fixture-v1"):
        raise ValueError("Unexpected provider.")
    request = ExportTraceServiceRequest()
    spans = request.resource_spans.add().scope_spans.add().spans
    expected = {}
    variants = report["variants"]
    if [v["variant"] for v in variants] != ["baseline", "compact", "compact_redis"]:
        raise ValueError("Expected all comparison variants.")
    phases = [(row["tenant"], row["phase"]) for row in variants[0]["requests"]]
    required = [(s.tenant, phase) for s in SCENARIOS for phase in ("cold", "repeat")]
    if phases not in (required, required[:2] + [(SCENARIOS[0].tenant, "refresh")] + required[2:]):
        raise ValueError("Unexpected workload.")
    for variant in variants:
        name = variant["variant"]
        if [(r["tenant"], r["phase"]) for r in variant["requests"]] != phases:
            raise ValueError("Mismatched comparison groups.")
        for row in variant["requests"]:
            receipt = UUID(row["call_id"])
            inputs, outputs = row["input_tokens"], row["output_tokens"]
            if any(type(n) is not int or n < 0 for n in (inputs, outputs)):
                raise ValueError("Invalid usage.")
            hit = row["reused"]
            if type(hit) is not bool or hit != (inputs == outputs == 0):
                raise ValueError("Inconsistent usage.")
            span = spans.add(name=f"{model}.{name}.{'reuse' if hit else 'summary'}",
                             trace_id=receipt.bytes, span_id=receipt.bytes[-8:],
                             start_time_unix_nano=row["start_ns"], end_time_unix_nano=row["end_ns"])
            for key, value in {
                "langsmith.span.kind": "chain" if hit else "llm",
                "langsmith.metadata.receipt": str(receipt),
                "langsmith.metadata.source": provider,
                "langsmith.metadata.variant": name,
                "gen_ai.request.model": model,
            }.items():
                span.attributes.add(key=key).value.string_value = value
            if not hit:
                span.attributes.add(key="gen_ai.usage.input_tokens").value.int_value = inputs
                span.attributes.add(key="gen_ai.usage.output_tokens").value.int_value = outputs
            expected[str(receipt)] = (inputs, outputs)
    if len(expected) != len(spans):
        raise ValueError("Expected distinct receipts.")
    return request.SerializeToString(), expected


def verify(session, project, expected):
    for delay in (1, 2, 4, 8):
        time.sleep(delay)
        response = session.get(HOST + "/api/v1/sessions", params={"name": project}, timeout=10)
        response.raise_for_status()
        ids = [p["id"] for p in response.json() if p["name"] == project]
        if not ids:
            continue
        response = session.post(HOST + "/api/v1/runs/query", json={
            "session": ids, "limit": 100, "select": ["extra", "prompt_tokens", "completion_tokens"],
        }, timeout=10)
        response.raise_for_status()
        found = {}
        for run in response.json()["runs"]:
            key = (run.get("extra") or {}).get("metadata", {}).get("receipt")
            if key in expected:
                found[key] = (run.get("prompt_tokens") or 0, run.get("completion_tokens") or 0)
        if found == expected:
            return
    raise RuntimeError(f"Read back {len(found) if ids else 0} receipts without a full usage match.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args()
    report = json.loads(args.report.read_text())
    body, expected = encode(report)
    project = "enterpriseops-summary-" + report["model"]
    if report.get("provider") == "gemini":
        project += "-developer"
    with requests.Session() as session:
        session.trust_env = False
        session.max_redirects = 0
        session.headers["x-api-key"] = sys.stdin.readline().strip()
        if not args.verify_only:
            response = session.post(HOST + "/otel/v1/traces", data=body, timeout=15,
                                    headers={"Content-Type": "application/x-protobuf", "Langsmith-Project": project})
            response.raise_for_status()
            if response.content and ExportTraceServiceResponse.FromString(response.content).partial_success.rejected_spans:
                raise RuntimeError("Partial trace rejection.")
        verify(session, project, expected)
        print(f"{project}: {len(expected)} receipts verified")
