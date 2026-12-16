import json
import os
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

import httpx2 as httpx

from enterpriseops_evals.measure_summaries import Measurement, run_comparison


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

    def test_gemini_comparison_accounts_for_cache_hits(self):
        from enterpriseops_evals.measure_summaries import MODEL

        provider = Measurement("gemini", f"models/{MODEL}", bearer="fixture-key")
        calls = []
        cache = MagicMock()
        pointers = {}
        cache.get.side_effect = pointers.get
        cache.set.side_effect = lambda k, v, ex: pointers.update({k: v})

        async def post(client, url, **kwargs):
            self.assertEqual(url, f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent")
            self.assertEqual(kwargs["headers"], {"x-goog-api-key": "fixture-key"})
            facts = json.loads(kwargs["json"]["contents"][0]["parts"][0]["text"])
            calls.append(facts)
            inputs = 10 if "from" in facts else 20
            return httpx.Response(200, json={
                "usageMetadata": {"promptTokenCount": inputs, "candidatesTokenCount": 3,
                                  "thoughtsTokenCount": 2, "totalTokenCount": inputs + 5},
                "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": str(facts)}]}}],
            })

        with TemporaryDirectory() as tmp, patch.object(httpx.AsyncClient, "post", post), \
                patch("enterpriseops_evals.measure_summaries.sleep") as pause:
            output = Path(tmp) / "comparison.json"
            report = run_comparison(provider, cache, output)
            self.assertEqual(len(calls), 13)
            self.assertTrue(pause.called)
            self.assertNotIn("fixture-key", output.read_text())
            self.assertEqual(report["provider"], "gemini")
            self.assertIsNone(report["billed_usd"])
            self.assertTrue(report["all_lexical_checks_passed"])
            self.assertEqual([v["estimated_reduction_percent"] for v in report["variants"]], [0, 20, 52])
