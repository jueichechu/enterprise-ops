"""Review aggregate source checks. Raw source rows are never needed here."""
import json
import sys


def findings(profile):
    defects = [{"check": item["check"], "action": item["remediation"]}
               for item in profile["checks"] if not item["passed"]]
    incomplete = []
    remedies = {
        "stale": "Check the latest ingestion run for delays.",
        "future": "Verify the source clock and timestamp conversion.",
        "no_recent_rows": "Check ingestion coverage in the assessment window.",
        "incompatible": "Repair the configured column mapping.",
        "defects": "Repair missing keys and reconcile duplicate keys.",
        "empty_window": "Collect rows before measuring key quality.",
        "unchecked": "Collect a bounded observation for the configured check.",
    }
    for check, passing in (("freshness", "current"), ("key_quality", "passed")):
        if check in profile and (status := profile[check]["status"]) != passing:
            target = incomplete if status in {"empty_window", "unchecked"} else defects
            target.append({"check": check, "action": remedies[status]})
    return {"status": "blocked" if defects else "incomplete" if incomplete else "ready",
            "actions": defects + incomplete}


if __name__ == "__main__":
    from contextlib import redirect_stdout
    from crewai.flow.flow import Flow, start

    profile = json.load(sys.stdin)

    class ReviewFlow(Flow):
        @start()
        def review_profile(self):
            return findings(profile)

    with redirect_stdout(sys.stderr):
        result = ReviewFlow(tracing=False).kickoff()
    print(json.dumps(result))
