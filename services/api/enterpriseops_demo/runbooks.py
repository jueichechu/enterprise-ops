"""Synthetic incident runbooks served by the disposable local demo."""
from base64 import b64encode
from datetime import datetime, timezone
from hashlib import sha256

import google_crc32c

from enterpriseops_api.gcs_runbooks import RunbookEvidence, RunbookSource, RunbookVersion
from enterpriseops_api.main import environment_app


def fixture_runbook(source: RunbookSource) -> RunbookEvidence:
    content = {
        "checkout.md": "Checkout recovery\n\nCompare the checkout deployment record with the saved proposal. "
                       "Confirm the rollback target before requesting review.",
        "retail.md": "Retail checkout recovery\n\nCheck the retail release ledger and the latest simulator "
                     "health observation before reviewing the proposed release.",
    }[source.object_name]
    raw = content.encode()
    version = RunbookVersion(bucket=source.bucket, name=source.object_name, generation="1", metageneration="1",
                             size=str(len(raw)), updated=datetime(2026, 12, 10, tzinfo=timezone.utc),
                             contentType="text/markdown",
                             crc32c=b64encode(google_crc32c.value(raw).to_bytes(4, "big")).decode())
    return RunbookEvidence(version=version, sha256=sha256(raw).hexdigest(), text=content)


app = environment_app({
    ("northstar-commerce", "demo", "INC-1042"): RunbookSource("demo-northstar", "checkout.md"),
    ("contoso-retail", "demo", "INC-2031"): RunbookSource("demo-contoso", "retail.md"),
}, fixture_runbook, "synthetic")
