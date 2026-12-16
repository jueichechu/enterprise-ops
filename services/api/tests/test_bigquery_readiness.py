import json
from pathlib import Path
import unittest
from unittest.mock import MagicMock

from requests import Response, Session

from enterpriseops_api.integrations.bigquery_readiness import Contract, LIMIT, Metadata, assess, read_table


EXAMPLES = Path(__file__).resolve().parents[1] / "examples/readiness"


def sample(name):
    contract = Contract.model_validate_json((EXAMPLES / f"{name}.contract.json").read_bytes())
    data = json.loads((EXAMPLES / f"{name}.metadata.json").read_text())
    return contract, data


class ReadinessTests(unittest.TestCase):
    def test_customer_mappings_and_source_scope(self):
        northstar, first = sample("northstar")
        contoso, second = sample("contoso")
        self.assertTrue(assess(northstar, Metadata.model_validate(first), source="synthetic")["schema_ready"])
        report = assess(contoso, Metadata.model_validate(second), source="synthetic")
        self.assertEqual([row["check"] for row in report["checks"] if not row["passed"]],
                         ["event_time (recorded_at)", "time_partition_column"])
        with self.assertRaisesRegex(ValueError, "another table"):
            assess(contoso, Metadata.model_validate(first), source="synthetic")

    def test_metadata_request_rejects_redirect_wrong_source_and_oversize(self):
        contract, metadata = sample("northstar")
        other, _ = sample("contoso")
        for status, body, error in (
            (302, b"", "HTTP 302"),
            (200, json.dumps(dict(metadata, tableReference=other.table.model_dump())).encode(), "different table"),
            (200, b"x" * (LIMIT + 1), "response limit"),
        ):
            with self.subTest(error=error):
                response = Response()
                response.status_code = status
                response._content = body
                response._content_consumed = True
                client = MagicMock(spec=Session)
                client.get.return_value = response
                with self.assertRaisesRegex(ValueError, error):
                    read_table(client, contract.table)
                self.assertFalse(client.get.call_args.kwargs["allow_redirects"])
                client.get.assert_called_once()

    def test_row_freshness_boundaries_and_legacy_contract(self):
        from datetime import datetime, timedelta, timezone
        from enterpriseops_api.integrations.bigquery_readiness import Observation

        contract, data = sample("northstar")
        metadata = Metadata.model_validate(data)
        now = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
        for minutes, status in ((0, "current"), (60, "current"), (61, "stale"), (121, "no_recent_rows"),
                                (-1, "future"), (None, "no_recent_rows")):
            with self.subTest(minutes=minutes):
                latest = now - timedelta(minutes=minutes) if minutes is not None else None
                result = assess(contract, metadata, source="live", observation=Observation(checked_at=now, latest_at=latest))
                self.assertEqual(result["freshness"]["status"], status)
        self.assertEqual(assess(contract, metadata, source="live")["freshness"]["status"], "unchecked")
        self.assertNotIn("freshness", assess(contract.model_copy(update={"freshness": None}), metadata, source="live"))
        contoso, data = sample("contoso")
        self.assertEqual(assess(contoso, Metadata.model_validate(data), source="synthetic")["freshness"]["status"], "incompatible")

    def test_query_limits_provenance_and_incomplete_result(self):
        from enterpriseops_api.integrations.bigquery_readiness import query_freshness

        contract, data = sample("northstar")
        metadata = Metadata.model_validate(data)
        result = {"jobComplete": True, "totalBytesProcessed": "1234",
                  "jobReference": {"projectId": "example-ops-dev", "jobId": "example"},
                  "rows": [{"f": [{"v": "2026-12-10 11:46:00+00"}, {"v": "3"}, {"v": "1"}, {"v": "1"}]}]}
        client = MagicMock(spec=Session)
        def reply(payload):
            response = Response()
            response.status_code = 200
            response._content = json.dumps(payload).encode()
            response._content_consumed = True
            client.post.return_value = response
        reply(result)
        observation = query_freshness(client, contract, metadata, "example-ops-dev")
        self.assertEqual(observation.key_counts.model_dump(), {"rows": 3, "missing": 1, "duplicates": 1})
        self.assertEqual(observation.bytes_processed, 1234)
        self.assertEqual(observation.query_job, "example-ops-dev:example")
        request = client.post.call_args.kwargs
        self.assertFalse(request["allow_redirects"])
        self.assertEqual(request["json"]["maximumBytesBilled"], str(contract.freshness.max_bytes_billed))
        self.assertEqual(request["json"]["jobTimeoutMs"], "8000")
        self.assertIn("WHERE `event_time` >= @since", request["json"]["query"])
        reply({"totalBytesProcessed": "1234"})
        self.assertEqual(query_freshness(client, contract, metadata, "example-ops-dev", dry_run=True), 1234)
        reply(result | {"jobComplete": False})
        with self.assertRaisesRegex(ValueError, "completed"):
            query_freshness(client, contract, metadata, "example-ops-dev")

    def test_key_quality_counts_only_in_window_and_keeps_raw_keys_private(self):
        contract, data = sample("northstar")
        rows = data["synthetic_rows"]["rows"]
        rows.append({"event_time": "2026-12-10T11:49:00Z", "customer_id": None})
        rows.append({"event_time": "2026-12-11T00:00:00Z", "customer_id": None})
        report = assess(contract, Metadata.model_validate(data), source="synthetic")
        self.assertEqual(report["freshness"]["status"], "future")
        self.assertEqual(report["key_quality"], {
            "column": "customer_id", "status": "defects", "counts": {"rows": 4, "missing": 2, "duplicates": 1},
        })
        self.assertNotIn("demo-01", json.dumps(report))
        rows.clear()
        empty = assess(contract, Metadata.model_validate(data), source="synthetic")
        self.assertEqual(empty["key_quality"]["status"], "empty_window")
        unchecked = assess(contract, Metadata.model_validate(data), source="live")
        self.assertIsNone(unchecked["key_quality"]["counts"])
        legacy = contract.model_copy(update={"unique_key": None})
        self.assertNotIn("key_quality", assess(legacy, Metadata.model_validate(data), source="synthetic"))
