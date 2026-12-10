import json
from pathlib import Path
import unittest
from unittest.mock import MagicMock

from requests import Response, Session

from enterpriseops_api.bigquery_readiness import Contract, LIMIT, Metadata, assess, read_table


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
