# EnterpriseOps

Investigate a failed deployment, review the evidence behind a rollback, and check whether a customer’s data is ready for integration.

[Open the application](https://enterpriseops-demo-309016891239.us-west1.run.app) · [Architecture](architecture/README.md) · [Evaluation results](evals/README.md) · [Run locally](#run-locally)

![Contoso checkout incident, proposed rollback and failed readiness checks](architecture/overview.png)

## Try the workflows

1. **Incident resolution.** Select Contoso Retail and open **View investigation**. Compare the deployment, logs, and runbook. Review the rollback or reject it, then inspect the outcome in **Agent Runs**.
2. **Data readiness.** Run the checks for both customers. Contoso has a timestamp and partition mismatch. Northstar has missing and duplicate customer keys.

The public application uses fictional customers and synthetic records. Changes affect only your isolated 30-minute session. The website runs on Cloud Run and stores visitor sessions in Neon PostgreSQL. Recorded investigations show earlier executions. Browsing does not trigger inference.

## Measured results

| Workload | Result |
| --- | --- |
| [120 local incident cases](evals/results/results.json) | 111 completed (92.5%). Nine missed a required citation. |
| [200 labeled queries](evals/results/results.json) | Mean Recall@5 rose from 0.6875 with keywords to 0.9525 with vectors. |
| [Checkpoint pruning](evals/results/state-pruning.json) | 40.5% fewer checkpoint row bytes with the same outcomes and citations. |
| [Five release summaries per configuration](evals/results/gemini-summary-costs.json) | Two cache hits reduced estimated inference cost by 39.4% against baseline with compact prompts and Redis. |

The incident suite uses deterministic responses. The cost comparison uses provider-reported tokens at published prices and excludes hosting. Compaction alone raised estimated cost by 0.46%.

## Repository map

| Directory | Responsibility |
| --- | --- |
| [apps/web](apps/web) | Next.js and TypeScript dashboard, visitor sessions and review interface |
| [services/api](services/api) | FastAPI, authorization, evidence retrieval, database migrations and execution worker |
| [services/supervisor](services/supervisor) | Delegation to scoped workflow specialists |
| [services/incident](services/incident) | Checkpointed investigation and approval handoff |
| [services/readiness](services/readiness) | Optional reviewer environment |
| [packages](packages) | Shared tracing, service identity and readiness checks |
| [evals](evals) | Labeled workloads, reproducible comparisons and recorded results |
| [infra](infra) | Terraform for private deployment rehearsals |

## Run locally

Install Node.js 22.12+ and npm. From the repository root run

```sh
npm --prefix apps/web ci
npm --prefix apps/web run dev
```

Open [localhost:3001](http://127.0.0.1:3001/). This mode uses browser-local state and recorded readiness reports. Reload to reset.

For server-side state, follow the [visitor simulator setup](apps/web/DEMO.md). For sign-in, persistent approvals and worker verification, use the [local workflow guide](services/api/README.md#run-the-signed-in-local-demo).

For the default local test suite, install uv, Python 3.11 and 3.14, and PostgreSQL 18 server tools. Run `make setup` and `make test` as a non-root user. See [Makefile](Makefile) for individual checks.
