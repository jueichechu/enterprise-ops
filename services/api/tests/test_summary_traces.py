"""Verify the SmithDB wire contract without a workspace or network access."""
from io import StringIO
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch
from uuid import uuid4

import requests

try:
    from enterpriseops_evals import summary_traces as traces
except ModuleNotFoundError as exc:
    if exc.name != "opentelemetry.proto":
        raise
    raise unittest.SkipTest("requires the API traces extra") from exc


PROJECT = "enterpriseops-summary-fixture-v1"
PROJECT_ID = str(uuid4())
PROJECTS = {"items": [{"name": PROJECT, "id": PROJECT_ID}]}
REPORT = {"variants": [{"requests": [{"start_ns": 1_700_000_000_123_456_789}]}]}
RUN = {"metadata": {"receipt": "a"}, "prompt_tokens": 7, "completion_tokens": 3}


def response(body, status=200):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(body).encode()
    return result


@patch.object(traces.time, "sleep")
class SummaryTraces(unittest.TestCase):
    def setUp(self):
        self.session = requests.Session()
        self.addCleanup(self.session.close)
        self.send = self.enterContext(patch.object(self.session, "send"))

    def test_historical_receipts_across_pages(self, sleep):
        self.send.side_effect = [
            response({"items": [], "next_cursor": "projects"}), response(PROJECTS),
            response({"items": [RUN, {"metadata": None}], "next_cursor": "runs"}),
            response({"items": [{"metadata": {"receipt": "cached"}, "prompt_tokens": None}]}),
        ]
        traces.verify(self.session, PROJECT, {"a": (7, 3), "cached": (0, 0)}, REPORT)
        first, second, query, more = [c.args[0] for c in self.send.call_args_list]
        self.assertEqual(first.url, traces.HOST + "/api/v2/sessions?name=" + PROJECT)
        self.assertIn("cursor=projects", second.url)
        self.assertEqual((query.method, query.url), ("POST", traces.HOST + "/api/v2/runs/query"))
        self.assertEqual(json.loads(query.body), {
            "project_ids": [PROJECT_ID], "page_size": 100,
            "selects": ["ID", "METADATA", "PROMPT_TOKENS", "COMPLETION_TOKENS"],
            "min_start_time": "2023-11-14T22:13:19+00:00",
            "max_start_time": "2023-11-14T22:13:21+00:00",
        })
        self.assertEqual(json.loads(more.body), {**json.loads(query.body), "cursor": "runs"})

    def test_eventual_consistency_and_rate_limit(self, sleep):
        self.send.side_effect = [response({"items": []}), response(PROJECTS), response({}, 429),
                                 response(PROJECTS), response({"items": [RUN]})]
        traces.verify(self.session, PROJECT, {"a": (7, 3)}, REPORT)
        self.assertEqual(sleep.call_count, 3)

    def test_wrong_counts_never_verify(self, sleep):
        self.send.side_effect = [response(PROJECTS), response({"items": [RUN]})] * 4
        with self.assertRaisesRegex(RuntimeError, "without a full usage match"):
            traces.verify(self.session, PROJECT, {"a": (7, 4)}, REPORT)

    def test_rejects_malformed_data_and_cursor_loops(self, sleep):
        loop = {"items": [], "next_cursor": "same"}
        for page in [{"runs": [RUN]}, {"items": [{**RUN, "prompt_tokens": True}]}, loop]:
            with self.subTest(page=page), self.assertRaises(ValueError):
                self.send.side_effect = [response(PROJECTS), response(page), response(page)]
                traces.verify(self.session, PROJECT, {"a": (7, 3)}, REPORT)

    def test_no_fallback_on_auth_or_retirement_errors(self, sleep):
        for status in (401, 403, 410):
            self.send.reset_mock()
            self.send.side_effect = [response(PROJECTS), response({}, status)]
            with self.assertRaises(requests.HTTPError):
                traces.verify(self.session, PROJECT, {"a": (7, 3)}, REPORT)
            self.assertEqual(self.send.call_count, 2)

    def test_cli_workspace_and_verify_only(self, sleep):
        workspace = str(uuid4())
        for verify_only in (True, False):
            self.send.reset_mock()
            upload = requests.Response()
            upload.status_code, upload._content = 200, b""
            self.send.side_effect = ([] if verify_only else [upload]) + [
                response(PROJECTS), response({"items": [RUN]})]
            args = ["summary_traces", "report.json"] + (["--verify-only"] if verify_only else [])
            with (patch.object(traces.sys, "argv", args), patch.object(traces.sys, "stdin", StringIO("test-key\n")),
                  patch.dict(os.environ, LANGSMITH_WORKSPACE_ID=workspace),
                  patch.object(Path, "read_text", return_value=json.dumps({**REPORT, "model": "fixture-v1"})),
                  patch.object(traces, "encode", return_value=(b"spans", {"a": (7, 3)})),
                  patch.object(requests, "Session", return_value=self.session)):
                traces.main()
            calls = [c.args[0] for c in self.send.call_args_list]
            self.assertEqual(len(calls), 2 if verify_only else 3)
            if not verify_only:
                self.assertEqual(calls[0].url, traces.HOST + "/otel/v1/traces")
                self.assertEqual(calls[0].body, b"spans")
            for request in calls:
                self.assertEqual(request.headers["x-api-key"], "test-key")
                self.assertEqual(request.headers["X-Tenant-Id"], workspace)
