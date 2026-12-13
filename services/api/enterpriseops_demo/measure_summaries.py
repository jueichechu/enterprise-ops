"""One opt-in Vertex comparison against the disposable synthetic release workload."""
import argparse
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import monotonic

import httpx2 as httpx

from enterpriseops_api.summary_cache import configured_cache
from enterpriseops_api.summary_provider import SummaryProvider
from .__main__ import temporary_database
from .evaluate_summaries import evaluate

MODEL = "gemini-3.1-flash-lite"
# Global text rates per million tokens, https://cloud.google.com/model-garden/pricing
RATES = {"date": "2026-12-13", "input_usd_per_million": 0.25, "output_usd_per_million": 1.50}


@dataclass
class Budget:
    attempts: int = 0
    deadline: float = field(default_factory=lambda: monotonic() + 3600)
    failure: str | None = None
    status: int | None = None
    output: Path | None = None
    receipts: list[dict] = field(default_factory=list)

    def checkpoint(self, result=None):
        if self.output is None:
            return
        if result is None:
            result = {"complete": False, "attempts": self.attempts, "failure": self.failure,
                      "http_status": self.status, "receipts": self.receipts}
        with NamedTemporaryFile(mode="w", dir=self.output.parent, delete=False) as tmp:
            json.dump(result, tmp, indent=2)
            tmp.write("\n")
        Path(tmp.name).replace(self.output)

    def reject(self, status, message):
        self.status = status
        self.failure = ("billing_or_region" if status == 403 and isinstance(message, str)
                        and "eligible paid billing account in a supported region" in message
                        else "provider_http_error")
        # The API catches ValueError and finalizes the reserved receipt as unavailable.
        raise ValueError(self.failure)


@dataclass(frozen=True)
class Measurement(SummaryProvider):
    bearer: str = field(repr=False, kw_only=True)
    budget: Budget = field(default_factory=Budget, repr=False, kw_only=True)

    async def request(self, payload):
        if (self.budget.attempts >= 13 or monotonic() >= self.budget.deadline
                or len(json.dumps(payload).encode()) > 4096 or payload["generationConfig"]["maxOutputTokens"] > 192):
            raise RuntimeError("Experiment limit reached.")
        self.budget.attempts += 1
        async with httpx.AsyncClient(trust_env=False, timeout=30) as client:
            response = await client.post(f"https://aiplatform.googleapis.com/v1/{self.target}:generateContent",
                                         headers={"Authorization": "Bearer " + self.bearer,
                                                  "x-goog-user-project": self.target.split("/")[1]}, json=payload)
            if response.status_code != 200:
                try:
                    message = response.json().get("error", {}).get("message")
                except (ValueError, AttributeError):
                    message = None
                self.budget.reject(response.status_code, message)
            body = response.json()
            if body.get("usageMetadata", {}).get("cachedContentTokenCount", 0):
                self.budget.failure = "provider_cache_pricing"
                raise ValueError(self.budget.failure)
            return body

    def record(self, row, receipt, facts, started, ended, variant):
        self.budget.receipts.append({
            "variant": variant, "phase": row["phase"], "call_id": receipt["call_id"],
            "state": receipt["state"], "usage": receipt["usage"], "reused_from": receipt["reused_from"],
        })
        self.budget.checkpoint()
        if self.budget.failure:
            raise RuntimeError(f"Attempt {self.budget.attempts} stopped ({self.budget.failure}).")

        text = (receipt["summary"] or "").lower()
        # Fixed lexical rubric for these two synthetic fixtures. Paraphrases may miss.
        terms = ("checkout", "connection", "timeout") if "timeout" in facts["change"] else (
            "inventory", "reserv", "connection")
        versions = re.findall(r"\b\d+\.\d+\.\d+\b", text.replace("v", " "))
        row["facts_preserved"] = (set(versions) == {facts[k].lstrip("v") for k in ("previous", "deployed")}
                                  and all(term in text for term in terms))
        usage = receipt["usage"]
        if row["reused"]:
            if usage is not None:
                raise RuntimeError("Cache hit recorded duplicate usage.")
            inputs = outputs = 0
        else:
            if not usage or receipt["state"] != "completed":
                raise RuntimeError("Missing completed provider receipt.")
            inputs = usage["promptTokenCount"]
            outputs = usage["candidatesTokenCount"] + usage.get("thoughtsTokenCount", 0)
            if inputs + outputs != usage["totalTokenCount"]:
                raise RuntimeError("Unreconciled token count.")
        row.update(call_id=receipt["call_id"], reused_from=receipt["reused_from"],
                   start_ns=started, end_ns=ended, input_tokens=inputs, output_tokens=outputs)

    def report(self, results):
        if self.mode == "synthetic":
            return {"source": "synthetic", "model": "fixture-v1", "variants": results}
        if self.budget.attempts != sum(v["provider_calls"] for v in results):
            raise RuntimeError("Dispatch and usage counts disagree.")
        for variant in results:
            rows = variant["requests"]
            inputs, outputs = (sum(r[k] for r in rows) for k in ("input_tokens", "output_tokens"))
            cost = (inputs * RATES["input_usd_per_million"] + outputs * RATES["output_usd_per_million"]) / 1e6
            variant.update(input_tokens=inputs, output_tokens=outputs, estimated_usd=cost,
                           lexical_passes=sum(r["facts_preserved"] for r in rows))
        return {"source": "Vertex global, synthetic releases, local PostgreSQL and Redis", "model": MODEL,
                "rates": RATES, "variants": results}


def run_comparison(provider, cache, output, *, refresh=True):
    # Never overwrite an earlier run. Partial results cannot be scored or traced.
    with output.open("x"):
        pass
    budget = provider.budget
    budget.output = output
    budget.checkpoint()
    try:
        with cache, TemporaryDirectory(dir="/tmp") as tmp, temporary_database(Path(tmp)) as dsn:
            result = evaluate(dsn, Path(tmp) / "ledger.sqlite3", cache, measurement=provider, refresh=refresh)
    except Exception:
        budget.failure = budget.failure or "comparison_interrupted"
        budget.checkpoint()
        raise
    budget.checkpoint({"complete": True, **result})
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--project")
    source.add_argument("--fixture", action="store_true")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    cache = configured_cache()
    if not cache or (args.project is not None and not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", args.project)):
        parser.error("Set a disposable Redis URL and Google Cloud project.")
    if args.fixture:
        provider = Measurement("synthetic", "fixture-v1", bearer="")
    else:
        token = sys.stdin.readline().strip()
        if not token:
            parser.error("Pipe a short-lived Google access token on stdin.")
        target = f"projects/{args.project}/locations/global/publishers/google/models/{MODEL}"
        provider = Measurement("vertex", target, bearer=token)
    run_comparison(provider, cache, args.output)
