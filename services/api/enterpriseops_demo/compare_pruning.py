"""Compare two completed, frozen ReAct benchmarks without publishing raw evidence."""
import argparse
import json
from pathlib import Path
from statistics import median

from . import benchmark_data


def compare(full, pruned):
    benchmark_data.verify()
    expected = [case["incident"] for case in benchmark_data.dataset()[0]]
    sizes = ("terminal_bytes", "peak_bytes", "checkpoint_bytes")
    invariant = ("id", "status", "failed", "actions", "citations", "calls", "tokens", "snapshots")
    runs = {}
    for name, result in (("full", full), ("pruned", pruned)):
        rows = result["rows"]
        if (result["suite"] != "react" or result["pruned"] is not (name == "pruned")
                or result["inputs"] != benchmark_data.signature() or result["model"] != full["model"]
                or result["onnxruntime"] != full["onnxruntime"] or [row["id"] for row in rows] != expected):
            raise ValueError("Expected matched full and pruned runs on the frozen incident set.")
        runs[name] = {k: sum(row[k] for row in rows) for k in (*sizes, "calls", "tokens", "snapshots")}
        runs[name]["median_ms"] = round(median(row["elapsed_ms"] for row in rows), 3)
        runs[name]["completed"] = sum(not row["failed"] for row in rows)
    for before, after in zip(full["rows"], pruned["rows"], strict=True):
        for key in invariant:
            if before[key] != after[key]:
                raise ValueError(f"Mismatch in {key} for {before['id']}")
        if set(after["failed"]) - {"historical_evidence"}:
            raise ValueError(f"Workflow checks failed for {after['id']}")
    return {
        "source": "Local PostgreSQL, deterministic decisions and token counts",
        "inputs": full["inputs"], "embedding_model": full["model"], "cases": len(expected),
        "matched_fields": list(invariant), **runs,
        "reduction_percent": {k: round(100 * (1 - runs["pruned"][k] / runs["full"][k]), 2) for k in sizes},
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("full", type=Path)
    parser.add_argument("pruned", type=Path)
    args = parser.parse_args()
    print(json.dumps(compare(json.loads(args.full.read_text()), json.loads(args.pruned.read_text())), indent=2))
