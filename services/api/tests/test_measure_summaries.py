import json
import os
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

import httpx2 as httpx

from enterpriseops_demo.measure_summaries import Measurement, run_comparison


@unittest.skipUnless(which("pg_ctl") and which("initdb") and os.geteuid() != 0, "requires local PostgreSQL")
class ComparisonFailure(unittest.TestCase):
    def test_success_then_eligibility_denial(self):
        provider = Measurement("vertex", "projects/example/locations/global/publishers/google/models/test",
                               bearer="private-test-token")
        usage = {"promptTokenCount": 10, "candidatesTokenCount": 8, "totalTokenCount": 18}
        bodies = []

        async def post(client, url, **kwargs):
            bodies.append(kwargs["json"])
            if len(bodies) == 1:
                return httpx.Response(200, json={
                    "usageMetadata": usage,
                    "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "Private answer"}]}}],
                })
            return httpx.Response(403, json={"error": {
                "message": "Access requires an eligible paid billing account in a supported region, private detail."
            }})

        with TemporaryDirectory() as tmp, patch.object(httpx.AsyncClient, "post", post):
            output = Path(tmp) / "comparison.json"
            with self.assertRaisesRegex(RuntimeError, "billing_or_region"):
                run_comparison(provider, MagicMock(), output)
            raw = output.read_text()
            report = json.loads(raw)
            self.assertFalse(report["complete"])
            self.assertNotIn("variants", report)
            self.assertNotIn("private", raw.lower())
            self.assertEqual(report["http_status"], 403)
            first, second = report["receipts"]
            self.assertEqual(first["usage"], usage)
            self.assertEqual(second["state"], "unavailable")
            self.assertIsNone(second["usage"])
            with self.assertRaises(FileExistsError):
                run_comparison(provider, MagicMock(), output)
            self.assertEqual(len(bodies), 2)
            self.assertEqual(bodies[0], bodies[1])
