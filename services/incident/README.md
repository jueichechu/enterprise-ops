# Incident runtime

Use Python 3.11 and install `requirements.txt` in a separate virtual environment. From `services/api`, run the local walkthrough with the API environment:

```sh
python -m enterpriseops_demo --scenario changed-runbook --incident-runtime-python /absolute/path/to/runtime/bin/python
```

The graph checks the release record and runbook reference for each assigned proposal. It pauses for the review API's decision and worker result. The launcher prints a correlated trace on each transition. Its checkpoint database and fictional view-only sessions are disposable.

For a repeatable success and escalation rehearsal, run `python -m enterpriseops_demo.incident_trace --runtime-python /absolute/path/to/runtime/bin/python`. This uses separate processes to verify checkpoint resume and terminal replay.

For standalone use, set `ENTERPRISEOPS_INCIDENT_CHECKPOINT_DSN` to a dedicated PostgreSQL database and run `incident_runtime.py setup` with the runtime interpreter. Set `ENTERPRISEOPS_API_URL` and a scoped `ENTERPRISEOPS_REVIEW_TOKEN`, then run `incident_runtime.py advance --run-id UUID --action-id UUID` for each observation. The API must be reachable with that credential. A terminal trace records the outcome for one proposal fingerprint.
