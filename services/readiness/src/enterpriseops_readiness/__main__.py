import json
import sys

from enterpriseops_shared.readiness import findings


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
