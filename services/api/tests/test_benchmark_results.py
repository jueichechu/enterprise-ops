"""Check the published scores against the frozen labels and per-case artifacts."""
import json
from statistics import mean
import unittest

from enterpriseops_evals import benchmark_data as data


def records(suite):
    return [json.loads(line) for line in (data.RESULTS / f"{suite}.jsonl").read_text().splitlines()]


class BenchmarkResults(unittest.TestCase):
    def test_paired_results_match_frozen_inputs(self):
        data.verify()
        cases, queries, documents = data.dataset()
        summary = json.loads((data.RESULTS / "results.json").read_text())
        for suite in ("baseline", "delegated", "react", "search"):
            self.assertEqual(summary[suite]["inputs"], data.signature())
        for suite in ("baseline", "delegated", "react"):
            rows = records(suite)
            self.assertEqual([r["id"] for r in rows], [c["incident"] for c in cases])
            failed = [r["id"] for r in rows if r["failed"]]
            self.assertEqual(summary[suite]["failed_cases"], failed)
            self.assertEqual(summary[suite]["completion_rate"], 1 - len(failed) / len(cases))
            for row, case in zip(rows, cases, strict=True):
                if suite == "react":
                    self.assertEqual(row["actions"][-1], "request_review")
                    self.assertCountEqual(row["actions"][:-1], ["read_release", "read_history", "read_runbook"])
                if not row["failed"]:
                    self.assertEqual(row["status"], case["status"])
        results = records("search")
        for method in ("lexical", "vector"):
            recall = []
            for row, query in zip(results, queries, strict=True):
                self.assertEqual({k: row[k] for k in query}, query)
                scope = {doc[0] for doc in documents[query["tenant"]]}
                self.assertTrue(set(row[method]) <= scope)
                self.assertLessEqual(len(row[method]), 5)
                self.assertEqual(len(row[method]), len(set(row[method])))
                labels = set(query["relevant"])
                self.assertTrue(labels <= scope)
                recall.append(len(labels.intersection(row[method])) / len(labels))
            self.assertEqual(summary["search"]["recall_at_5"][method], mean(recall))
