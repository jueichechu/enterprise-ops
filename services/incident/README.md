# Incident runtime

Run `uv sync --locked --project services/incident` from the repository root. From `services/api`, run the local walkthrough with the API environment:

```sh
python -m enterpriseops_demo --scenario changed-runbook --incident-runtime-python /absolute/path/to/runtime/bin/python
```

The graph checks the release record and runbook reference for each assigned proposal. It pauses for the review API's decision and worker result. The launcher prints a correlated trace on each transition. Its checkpoint database and fictional view-only sessions are disposable.

For a repeatable success and escalation rehearsal, run `python -m enterpriseops_demo.incident_trace --runtime-python /absolute/path/to/runtime/bin/python`. This uses separate processes to verify checkpoint resume and terminal replay.

For standalone use, set `ENTERPRISEOPS_INCIDENT_CHECKPOINT_DSN` to a dedicated PostgreSQL database and run `python -m enterpriseops_incident.incident_runtime setup` with the runtime interpreter. Set `ENTERPRISEOPS_API_URL` and a scoped `ENTERPRISEOPS_REVIEW_TOKEN`, then run `python -m enterpriseops_incident.incident_runtime advance --run-id UUID --action-id UUID` for each observation. The API must be reachable with that credential. A terminal trace records the outcome for one proposal fingerprint.

### Supervisor delegation

Run `uv sync --locked --project services/supervisor` from the repository root. Add `--supervisor-python /absolute/path/to/supervisor/bin/python` to either walkthrough above. The demo provisions a run-scoped supervisor with observation permissions. Each retry uses the same operation ID, proposal fingerprint and child checkpoint. A replaced proposal needs a new operation ID.

Existing databases need migration 0011 and the corresponding review-service grants. For standalone use, provision the supervisor principal in `incident_supervisors` for the exact run and call `python -m enterpriseops_supervisor.supervisor advance` with the runtime interpreter, run ID, action ID and operation ID. The supervised walkthrough starts a separate loopback A2A 1.0 JSON-RPC service. For standalone HTTP use, run `uvicorn enterpriseops_incident.service:from_environment` from this directory. Configure the API origin, checkpoint DSN and a random URL-safe `ENTERPRISEOPS_SPECIALIST_KEY` (at least 32 random bytes). Give the supervisor the same service key and use `--specialist-url ORIGIN` in place of `--runtime-python`. Only the specialist needs the checkpoint DSN in HTTP mode.

`SendMessage` advances one authorized observation. `GetTask` reads its saved result, including after restart or a lost reply. Both require the service key and a current delegated run session. Use HTTPS outside loopback.

The supervised walkthrough calls the supervisor over HTTP. To invoke a private deployment from an authorized service identity, set `ENTERPRISEOPS_SUPERVISOR_URL` to the service origin, `ENTERPRISEOPS_RUNTIME_AUTH=cloud-run`, and `ENTERPRISEOPS_REVIEW_TOKEN` to the assigned run session. Run `python observe.py advance --run-id UUID --action-id UUID --operation-id UUID` from this directory or the incident image. Keep the operation ID for retries and process restarts. Use `watch` to follow review and worker transitions.

Incident traces include historical source references and versions selected from the verified release description. Replay returns only versions still assigned to the investigation. From the API environment in `services/api`, run `python -m enterpriseops_evals.evaluate_incidents --runtime-python "$runtime_python" --supervisor-python "$supervisor_python" --output results.json`. Add `--embedding-dir "$model_dir"` for vector search. The [eight labeled cases](../../evals/datasets/cases.json) check the review gate, terminal reason, worker outcome, simulator effect, citations and replay. [Recorded vector results](../../evals/results/vector-results.json)

To capture workflow timings locally, run `uv sync --locked --extra traces --extra vector` in `services/api` and add `--trace-output spans.json` to the incident evaluation. Join observations to cases using the run and operation IDs. Durations include child work; retrieval measures the specialist's authenticated search request. Model tokens and inference cost remain unmeasured for these deterministic cases. [Recorded local timings](../../evals/results/workflow-timings.json)

For configured services, set `ENTERPRISEOPS_TRACE_ENDPOINT` to the collector's OTLP/HTTP traces URL in each supervisor and specialist process. Export is opt-in. Spans carry operation names, correlation IDs and retrieval method/count. The readiness supervisor also times its isolated reviewer.

### Advisory release summaries

Add `--fixture-summaries` to the incident demo or evaluator to exercise one synthetic summary per proposal. The trace includes its call ID, release reference and reported usage. The fixture makes no external inference request.

The optional Vertex adapter runs in the API. Set `ENTERPRISEOPS_SUMMARY_PROVIDER=vertex` and `ENTERPRISEOPS_SUMMARY_TARGET=projects/PROJECT/locations/REGION/publishers/google/models/MODEL` on a service with an attached inference identity. Set `ENTERPRISEOPS_EVIDENCE_SUMMARIES=1` on the incident specialist. Apply migration 0015 and its review-service grants, then provision one enabled ledger row for the exact run, action, proposal fingerprint, principal, provider and target.

Only the verified release change and its two versions enter the prompt. The API reserves the call before sending it. A lost response or interrupted reservation consumes that allowance; retries read its state. Set the row's `enabled` flag to false to revoke access while retaining usage.

### Bounded ReAct investigation

Apply migration 0019 before upgrading the API. Existing tool grants still allow one read. With `ENTERPRISEOPS_INCIDENT_TOOL_CHOICE=1`, provision a `tool_choice` row per decision, numbered from 1 with the same `decision_limit` (up to 5) and identical scope. The private rehearsal initializer accepts `decision_limit` and defaults to 1.

Each LangGraph turn selects an unused release, history or runbook read, requests human review after both mandatory checks, or escalates. Only the API supplies verified observations and citation counts to the next decision. Admissions stop after 40 seconds or when the 8,192-token allowance lacks room for another bounded request. Replay reuses reserved calls. No model action approves a rollback.

Use `--fixture-tool-choice` with `enterpriseops_demo.incident_trace` for a four-decision local rehearsal and changed-runbook escalation. The `react` benchmark suite uses the same deterministic provider.

To verify live tool selection, replace `--fixture-tool-choice` with `--gemini`, include `--supervisor-python`, and supply a verified free-tier Gemini Developer API key on stdin. The local rehearsal sends release facts and observation summaries for two cases, with at most four calls each. Use `--decision-output recording.json` for sanitized actions and token counts. This command runs separately from the website and the 120-case benchmark.

The graph checkpoints changed fields and retains decision IDs and evidence pins. It restores provider usage from authorized API receipts on delivery. Set `ENTERPRISEOPS_PRUNE_STATE=0` to reproduce the full-state workflow.

### Scoped summary reuse

Apply migration 0018 and the updated API grants. Set `ENTERPRISEOPS_COMPACT_SUMMARY=1` to shorten the summary prompt. For reuse, configure `ENTERPRISEOPS_SUMMARY_REDIS_URL` (TLS outside loopback) and assign the same non-null `reuse_group` UUID to eligible summary grants within a run and principal. Rotate the group on permission change or refresh. Revoking the original grant blocks dependent reads. Tool choices never use this cache.

From `services/api`, run `python -m enterpriseops_evals.evaluate_summaries --output results.json` with a disposable Redis instance and PostgreSQL tools. Each tenant submits a cold request, an equivalent proposal, and an explicit refresh. The [local comparison](../../evals/results/summary-reuse.json) counts UTF-8 prompt bytes and synthetic calls. Replays consume no additional usage.

For a 15-request trace comparison, run `uv sync --locked --extra traces --extra vector` in `services/api`. Run `python -m enterpriseops_evals.measure_summaries --fixture --output report.json` with the same local dependencies. Fixture token counts are synthetic. Replacing `--fixture` with `--project PROJECT` and piping a Google access token on stdin allows up to 13 paid Vertex requests. For the Gemini Developer API, use `--gemini` with a verified free-tier key on stdin. Check the project tier first. The runner cannot verify billing. It compares 13 calls across three variants at published text rates and checks release numbers and keywords. Estimates exclude infrastructure and do not represent billed amounts.

To export receipt IDs, timings and usage to LangSmith US, pass a workspace key on stdin to `python -m enterpriseops_evals.summary_traces report.json`. For an organization-scoped key, also set `LANGSMITH_WORKSPACE_ID` to the workspace UUID. Use `--verify-only` with the original report to check retained traces through SmithDB without resending them.

The [Gemini free-tier benchmark](../../evals/results/gemini-summary-costs.json) used two synthetic releases and five requests per variant. Compaction alone raised estimated inference cost by 0.46%. With two Redis hits, the compact variant cost 39.4% less than baseline at published rates. All 15 summaries passed the version and keyword checks, and LangSmith usage matched all 15 receipts.
