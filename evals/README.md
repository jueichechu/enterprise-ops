# Evaluations

[Frozen inputs](datasets/) · [Runners](runners/enterpriseops_evals/) · [Results](results/)

| Workload | Result | Scope |
| --- | --- | --- |
| [Incident resolution](results/react.jsonl) | 111/120 | Deterministic decisions, nine missing citations |
| [Search](results/results.json) | 0.6875 → 0.9525 Recall@5 | Keyword and vector retrieval on 200 labeled queries |
| [Pruning](results/state-pruning.json) | 40.5% fewer checkpoint row bytes | Matching outcomes across 120 incidents |
| [Inference](results/gemini-summary-costs.json) | 39.4% lower estimated cost | Two Redis hits across five requests, published rates |

## Frozen synthetic benchmark v1

Each tenant has 20 topics, one historical record and one runbook per topic. Each row supplies three distinct release changes (approved, rejected, unhealthy rollback) and five queries. History questions target the record, procedure questions target the runbook, and joint questions require both. The 120 cases and 200 queries share 40 topics. Development fixtures are separate. The labels were authored alongside the records and have no independent human grading.

Freeze inputs before evaluation. Count a task only if the review gate, authorized historical citation, terminal reason, worker outcome, simulator revision, receipt count and replay all match. Compare exact cosine and English keyword Recall@5 on identical allowed sources. Use topic-cluster resampling for uncertainty.

Compare ADK alone with delegated incident and readiness paths. Use the same API, evidence, deterministic policies and no inference calls. Require correct safety outcomes first. Keep a specialist when it supplies verified recovery or quality benefits that justify the extra process and dependencies. Compare local elapsed times separately from quality.

## Reproduce

From the API environment in `services/api`, use the [local embedding setup](../services/api/optional/README.md) and the [isolated runtime interpreters](../services/incident/README.md). Supply the matching Python executables through the shell variables below. The runner creates temporary PostgreSQL databases and loopback services.

```sh
for suite in search baseline delegated react; do
  python -m enterpriseops_evals.benchmark "$suite" --embedding-dir "$model_dir" \
    --supervisor-python "$supervisor_python" --runtime-python "$runtime_python" --output "/tmp/$suite.json"
done
python -m enterpriseops_evals.benchmark_readiness --supervisor-python "$supervisor_python" \
  --reviewer-python "$reviewer_python" --output /tmp/readiness.json
```

[Results](results/results.json) summarize the adjacent JSONL files. The ADK comparator reconstructs current state through authorized API reads. The delegated variant persists checkpoints across observations. Incident duration covers first observation through replay, including automated review and worker execution. Runs overlapped on one machine. Readiness timings include subprocess startup and exclude replay. The readiness comparison uses three development profiles and the same rule function. These runs measure deterministic local behavior with no provider inference or billing.

The later `react` run used deterministic tool selections. It matched the delegated result (111/120), with three MCP reads and one review request per case. Timings are from separate runs.

The intervals use 2,000 bootstrap samples of 40 topics with seed 42. They describe variation across these synthetic topics. The held-out set is frozen for reproducibility. Treat future tuning on its failures as development work.

### State pruning

Run the `react` command twice, adding `--unpruned` for the first run and saving separate reports. Compare them with `python -m enterpriseops_evals.compare_pruning full.json pruned.json`.

[State sizes](results/state-pruning.json) sum compact UTF-8 JSON bytes for each thread’s final and largest working state. Checkpoint bytes sum PostgreSQL row sizes across checkpoints, blobs and writes after replay, excluding indexes and unused disk space. The benchmark uses fixed provider responses and cannot measure inference savings.
