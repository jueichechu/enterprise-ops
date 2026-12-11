# Readiness assessment stages

Run the demo with `--readiness-python /path/to/venv/bin/python` to review the two tenants' aggregate profiles with the isolated CrewAI environment. Install this directory's requirements there. Both the baseline and CrewAI reviewer use the same checks for missing or incompatible fields, freshness and key quality.

From the API environment, the readiness CLI can commit a profile and finish it in another process. Use the same assigned run, action and assessment IDs for both commands.

```sh
python -m enterpriseops_api.bigquery_readiness "$contract" --synthetic "$metadata" --save-for "$run" "$action" "$assessment" --profile-only
python -m enterpriseops_api.bigquery_readiness "$contract" --save-for "$run" "$action" "$assessment" --resume --reviewer-python "$reviewer_python"
```

Apply migration 0012 and grant the trusted readiness writer SELECT and INSERT on the profiles and reports tables. Configure its connection through `ENTERPRISEOPS_READINESS_DSN`. Resume reads the committed profile without querying the source. A new observation or changed contract requires a new assessment ID. A completed review exits with status 1 if the configured checks require attention.
