"""Synthetic incident runbooks served by the disposable local demo."""
from base64 import b64encode
from datetime import datetime, timezone
from hashlib import sha256

import google_crc32c

from enterpriseops_api.integrations.gcs_runbooks import RunbookEvidence, RunbookSource, RunbookVersion
from enterpriseops_api.incidents.runbook_policy import RunbookPolicy


def fixture_runbook(source: RunbookSource) -> RunbookEvidence:
    content = {
        "checkout.md": "Checkout recovery\n\nCompare the checkout deployment record with the saved proposal. "
                       "Confirm the rollback target before requesting review.",
        "retail.md": "Retail checkout recovery\n\nCheck the retail release ledger and the latest simulator "
                     "health observation before reviewing the proposed release.",
    }[source.object_name]
    return runbook_evidence(source, content)


def runbook_evidence(source, content):
    raw = content.encode()
    version = RunbookVersion(bucket=source.bucket, name=source.object_name, generation="1", metageneration="1",
                             size=str(len(raw)), updated=datetime(2026, 12, 10, tzinfo=timezone.utc),
                             contentType="text/markdown",
                             crc32c=b64encode(google_crc32c.value(raw).to_bytes(4, "big")).decode())
    return RunbookEvidence(version=version, sha256=sha256(raw).hexdigest(), text=content)


SOURCES = {
    ("northstar-commerce", "demo", "INC-1042"): RunbookSource("demo-northstar", "checkout.md"),
    ("contoso-retail", "demo", "INC-2031"): RunbookSource("demo-contoso", "retail.md"),
}


def demo_policy(changed: bool = False) -> RunbookPolicy:
    def read(source: RunbookSource) -> RunbookEvidence:
        evidence = fixture_runbook(source)
        if changed and source.object_name == "retail.md":
            return evidence.model_copy(update={"version": evidence.version.model_copy(update={"generation": "2"})})
        return evidence
    return RunbookPolicy(SOURCES, read)


def create_app():
    import os
    from enterpriseops_api.main import environment_app
    policy = demo_policy(os.environ.get("ENTERPRISEOPS_DEMO_CHANGED_RUNBOOK") == "1")
    return environment_app(policy.sources, policy.reader, "synthetic")
