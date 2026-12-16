"""Export only measured summary timing, opaque receipt IDs and token counters to LangSmith US."""
import argparse
from datetime import UTC, datetime
import json
import os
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


def _items(fetch):
    seen = set()
    cursor = None
    while True:
        response = fetch({"cursor": cursor} if cursor else {})
        response.raise_for_status()
        page = response.json()
        if not isinstance(page, dict) or not isinstance(page.get("items"), list):
            raise ValueError("Invalid LangSmith page.")
        for item in page["items"]:
            if not isinstance(item, dict):
                raise ValueError("Invalid LangSmith item.")
            yield item
        cursor = page.get("next_cursor")
        if cursor is None:
            return
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            raise ValueError("Invalid LangSmith cursor.")
        seen.add(cursor)


def _read_usage(session, project, expected, window):
    projects = _items(lambda page: session.get(
        HOST + "/api/v2/sessions", params={"name": project, **page}, timeout=10))
    ids = [str(UUID(p["id"])) for p in projects if p.get("name") == project]
    if not ids:
        return {}
    query = {
        "project_ids": ids, "page_size": 100, **window,
        "selects": ["ID", "METADATA", "PROMPT_TOKENS", "COMPLETION_TOKENS"],
    }
    runs = _items(lambda page: session.post(
        HOST + "/api/v2/runs/query", json={**query, **page}, timeout=10))
    found = {}
    for run in runs:
        metadata = run.get("metadata")
        if metadata is None:
            continue
        if not isinstance(metadata, dict):
            raise ValueError("Invalid LangSmith run metadata.")
        key = metadata.get("receipt")
        if not isinstance(key, str) or key not in expected:
            continue
        # Cache hits are chain spans without token attributes.
        usage = tuple(0 if value is None else value for value in
                      (run.get("prompt_tokens"), run.get("completion_tokens")))
        if any(type(n) is not int or n < 0 for n in usage):
            raise ValueError("Invalid LangSmith token count.")
        if key in found and found[key] != usage:
            raise ValueError("Conflicting LangSmith receipt usage.")
        found[key] = usage
        if found == expected:
            break
    return found


def verify(session, project, expected, report):
    # SmithDB defaults to the last day. Include older replays and timestamp rounding.
    starts = [row["start_ns"] // 1_000_000_000 for v in report["variants"] for row in v["requests"]]
    window = {
        "min_start_time": datetime.fromtimestamp(min(starts) - 1, UTC).isoformat(),
        "max_start_time": datetime.fromtimestamp(max(starts) + 1, UTC).isoformat(),
    }
    for delay in (1, 2, 4, 8):
        time.sleep(delay)
        try:
            found = _read_usage(session, project, expected, window)
        except requests.HTTPError as exc:
            if delay == 8 or exc.response.status_code not in (429, 500, 502, 503, 504):
                raise
            continue
        if found == expected:
            return
    raise RuntimeError(f"Read back {len(found)} receipts without a full usage match.")


def main():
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
        if workspace := os.getenv("LANGSMITH_WORKSPACE_ID"):
            session.headers["X-Tenant-Id"] = str(UUID(workspace))
        if not args.verify_only:
            response = session.post(HOST + "/otel/v1/traces", data=body, timeout=15,
                                    headers={"Content-Type": "application/x-protobuf", "Langsmith-Project": project})
            response.raise_for_status()
            if response.content and ExportTraceServiceResponse.FromString(response.content).partial_success.rejected_spans:
                raise RuntimeError("Partial trace rejection.")
        verify(session, project, expected, report)
        print(f"{project}: {len(expected)} receipts verified")


if __name__ == "__main__":
    main()
