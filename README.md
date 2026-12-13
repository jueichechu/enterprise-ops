# EnterpriseOps

Evidence-based incident investigation and enterprise integration readiness, with explicit approval before customer-system changes.

**Current state** · The web application covers incident investigation, the incident queue, approvals, and run history. The sample workspace uses synthetic deployment records and a browser simulator. A registered Google sign-in client and a local worker verified the approval flow for provisioned review runs. A private Cloud Run worker also processed one authenticated Cloud Tasks delivery and reused the saved result on replay. The integration readiness workflow and persistent cloud deployment are planned.

## Product

EnterpriseOps is designed to bring two workflows into one interface.

1. **Incident investigation.** Understand the impact, inspect evidence, review a proposed change, approve or reject it, and verify the resulting simulator state.
2. **Integration readiness.** Inspect source connectivity, schemas, freshness, access, and data quality before using customer data in an operational workflow.

Managers, administrators, and engineers will work with shared customer, incident, evidence, run, and approval records. A technical view will expose execution detail within each user's access permissions.

## Run locally

Use Node.js 22.12 or later and npm. Run these commands from the repository root.

```bash
npm --prefix apps/web ci
npm --prefix apps/web run dev
```

Open [EnterpriseOps](http://127.0.0.1:3001/). The sample workspace has two fictional customers. Review the evidence, then approve or reject a simulated rollback. Reloading the page resets the sample workspace.

### Run the packaged dashboard

Build the Linux x86-64 image and start the sample workspace on your local machine.

```bash
docker build --platform linux/amd64 -t enterpriseops-web:local apps/web
docker run --rm -p 127.0.0.1:3001:8080 enterpriseops-web:local
```

Open [the dashboard](http://localhost:3001/). The container uses a non-root user, serves its own assets, and listens on the runtime `PORT` with a default of `8080`. The `/health` endpoint checks whether the dashboard process is responding. [Next.js standalone output](https://nextjs.org/docs/app/api-reference/config/next-config-js/output) · [Cloud Run container contract](https://docs.cloud.google.com/run/docs/container-contract)

To enable sign-in, supply the following settings when you run the image. Use an API and identity provider reachable from the dashboard and register the dashboard origin plus `/auth/review/callback` as the exact callback URL.

| Runtime setting | Purpose |
|---|---|
| `ENTERPRISEOPS_API_URL` | Base URL of the configured review API |
| `ENTERPRISEOPS_API_AUTH` | Set to `cloud-run` for a private Cloud Run API |
| `ENTERPRISEOPS_WEB_ORIGIN` | Dashboard origin seen by the browser |
| `ENTERPRISEOPS_OIDC_ISSUER` and `ENTERPRISEOPS_OIDC_AUDIENCE` | Issuer and web client ID that match the API configuration |
| `ENTERPRISEOPS_OIDC_AUTHORIZATION_URL` and `ENTERPRISEOPS_OIDC_TOKEN_URL` | Authorization and token endpoints for that client |
| `ENTERPRISEOPS_OIDC_CLIENT_SECRET` | Client secret supplied at runtime |

With `ENTERPRISEOPS_API_AUTH=cloud-run`, set `ENTERPRISEOPS_API_URL` to the receiving service's canonical HTTPS URL. Give the dashboard's attached service account Cloud Run Invoker on that service. The dashboard gets a service ID token from Cloud Run metadata, sends it in `X-Serverless-Authorization`, and keeps the signed-in review credential in `Authorization`. The local launcher runs with the authentication setting unset. [Cloud Run service authentication](https://docs.cloud.google.com/run/docs/authenticating/service-to-service)

The Terraform configuration defines the dashboard and internal API, their runtime identities, and the exact sign-in callback. See the deployment inputs and local plan checks. [Cloud Run configuration](infra/cloud-run/README.md)

### Run the signed-in local demo

Use Node.js 22.12 or later, Python 3.14, and PostgreSQL 18 server tools (`initdb` and `pg_ctl`) on your PATH. From the repository root, run these commands as a regular macOS or Linux user.

```bash
npm --prefix apps/web ci
npm --prefix apps/web run build
cd services/api
python3.14 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m enterpriseops_demo
```

Open the localhost address printed by the launcher. Select **Sign in to view assignments** and choose a fictional reviewer. Each reviewer has one assigned investigation. Open **Release evidence** to inspect the exact synthetic deployment linked to the rollback proposal. Approve a simulated rollback, then refresh its activity in **Agent Runs** to see the saved execution and verification. You can also reject a change or sign in as the other reviewer to explore a different investigation.

The launcher starts a disposable PostgreSQL instance, a local sign-in provider, the dashboard, and a rollback worker. It runs with synthetic data and needs no cloud credentials. Press Ctrl+C to stop the services and discard the demo state. Start it again for fresh assignments.

For proposals linked to the release ledger, the API checks the exact source record and both releases before it commits approval and queues work. If evidence is missing or differs from the proposal, the reviewer can reject the change or refresh the review after the ledger is restored.

The worker checks the linked evidence again immediately before it applies the rollback. The run outcome and activity show whether the worker blocked execution because the evidence was unavailable or differed from the proposal. The outcome explains how to resolve the evidence issue and request a new proposal for review. A worker recovering an already applied rollback uses the saved receipt. When running the API and worker separately, configure the release ledger on each with `ENTERPRISEOPS_EVIDENCE_DB`. The one-shot worker also accepts `--evidence-db`.

After correcting the ledger, sign in as the assigned proposer and select **Publish replacement proposal** from the blocked rollback review. The replacement uses the current simulator revision and matching release pair, receives a new operation ID, and waits for a fresh approval. Reviewers can open it from the same investigation. The replacement expires after 30 minutes.

For an existing deployment, apply [migration 0009](services/api/migrations/0009_replacement_target.sql) and set `ENTERPRISEOPS_PROPOSALS_DSN` on the API to a separate proposer role. Use the `demo_proposer` grants in the [local permission setup](services/api/enterpriseops_demo/grants.sql) as a reference and assign `propose` permission to the intended principal for that run.

The [incident runtime walkthrough](services/incident/README.md) records the evidence check, approval, and verified outcome for one proposal version. The changed-runbook scenario also records an escalation.

#### Demonstrate a blocked rollback and recovery

From `services/api`, start the signed-in demo in this mode.

```bash
.venv/bin/python -m enterpriseops_demo --scenario release-evidence-block
```

1. Sign in as **Contoso Retail**, open its assigned investigation, and approve the first simulated rollback.
2. Open the run activity and refresh to see **Rollback delivery blocked**. The launcher changed the disposable Contoso ledger just before the worker checked it and restored the record after the check.
3. Return to **Incidents**, select **End assignment session**, then sign in as **Contoso Retail proposer**. Open the rollback review and select **Publish replacement proposal**.
4. Switch back to **Contoso Retail** through the same assignment sign-in. Approve the replacement, then open and refresh **Run activity** to see the original block and verified recovery together.

### Read deployment evidence from the local service

With Python 3.14, run these commands from the repository root in one terminal.

```bash
cd services/api
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m enterpriseops_api.seed
.venv/bin/python -m uvicorn enterpriseops_api.main:app --host 127.0.0.1 --port 8001
```

In a second terminal, start the web app from the repository root with the service URL. If the web app is already running, stop it first.

```bash
ENTERPRISEOPS_API_URL=http://127.0.0.1:8001 npm --prefix apps/web run dev
```

Open a release in the evidence ledger to see its synthetic service record. The other records in the workspace use sample data. If a configured deployment read fails, the screen reports the missing evidence and pauses rollback review. Stop both servers with Ctrl+C when finished.

### Run delivery reconciliation

The dispatcher can check stale queue tasks and submit pending work for provisioned runs in one scheduled invocation. Configure `ENTERPRISEOPS_DISPATCHER_DSN`, `ENTERPRISEOPS_TASK_QUEUE`, `ENTERPRISEOPS_TASK_WORKER_URL`, and `ENTERPRISEOPS_TASK_INVOKER_EMAIL` for the service identity. Set `ENTERPRISEOPS_RECONCILIATION_SCOPES` to a JSON list of objects with `tenant_id`, `environment`, and `run_id`.

```bash
cd services/api
.venv/bin/python -m enterpriseops_api.cloud_dispatch --scheduled
```

Each invocation processes up to two task lookups and two submissions per configured run by default. It prints aggregate counts and exits with an error if a run fails. The command can serve as the entry point for a scheduled job.

### Read a configured Cloud Storage runbook

With read-only application credentials for a provisioned bucket, the API package can read an exact UTF-8 text or Markdown object up to 256 KiB. The command reports the verified object version and content digest. Use the bucket and object assigned to the source connection.

```bash
cd services/api
.venv/bin/python -m enterpriseops_api.gcs_runbooks BUCKET 'runbooks/checkout.md'
```

For signed-in investigations, set `ENTERPRISEOPS_RUNBOOK_SOURCES` on the API to a JSON array with `tenant_id`, `environment`, `incident_id`, `bucket`, and `object_name` per binding. **Open incident runbook** shows the verified text and object version. For rollback proposals using a configured runbook, include the deployment record and the reader’s `--proposal-reference` output in `evidence_refs`. Configure the same sources on the API and worker. Run the local demo with `--scenario changed-runbook` to see Contoso’s approval blocked after a version change.

### Queue GitHub deployment evidence for an incident

Set `ENTERPRISEOPS_GITHUB_DEPLOYMENT_SOURCES` on the intake and worker processes to a JSON list with `tenant_id`, `environment`, `incident_id`, `repository`, and `github_environment` for each configured source. Use the provisioned run and the restricted `ENTERPRISEOPS_INTAKE_DSN` to queue one deployment page. Set the repository-scoped `ENTERPRISEOPS_GITHUB_TOKEN` with Deployments read access on the worker.

```bash
cd services/api
.venv/bin/python -m enterpriseops_api.incident_deployments \
  --tenant CUSTOMER --environment demo --run-id RUN_UUID \
  --operation-id OPERATION_UUID --incident-id INC-1042
```

The command returns the durable task ID. Use the configured queue dispatcher, or run the worker directly with its `ENTERPRISEOPS_WORKFLOW_DSN` and the returned task ID.

```bash
.venv/bin/python -m enterpriseops_api.workflow_worker \
  --tenant CUSTOMER --environment demo --run-id RUN_UUID --task-id TASK_UUID
```

Results include the repository, environment, deployment IDs, commit hashes, and any next page. A new operation ID requests a new read. Reusing the operation ID with the same request recovers the original task.

From a signed-in run approval, select **Open investigation** to see GitHub evidence for the incident referenced by the rollback proposal. **Collect GitHub deployments** queues a fresh first page when the proposal references a single configured deployment incident, such as `deployment-INC-1042`. Use **Refresh evidence** after the worker completes the read, then select **Review rollback** to return to the approval. Enable the same source bindings on the approval API and give its review role select access to the `completed_at` column on `enterpriseops_workflow.dispatch_outbox` for the collection timestamp.

The investigation's **Activity** section shows the ten most recent collection requests and up to ten rollback attempts for the selected action. Each rollback event identifies its proposal version, so the original block and the replacement's approval, execution, and verification appear together. Refreshing evidence also refreshes activity. To enable receipt readback, grant the role configured in `ENTERPRISEOPS_APPROVALS_DSN` the following column access, substituting its login for `review_role`.

```sql
GRANT SELECT (tenant_id, environment, run_id, operation_id, action_id, version, fingerprint, release, executed_at)
    ON enterpriseops_workflow.rollback_receipts TO review_role;
```

### Open assigned investigations and run activity

In an identity-enabled dashboard, select **Sign in to view assignments** from **Incidents** or **Agent Runs**. **Open investigation** takes you to the evidence and proposed change. **View run activity** opens the run outcome and its recorded timeline. Both pages share the assignment session. Ending it closes the run sessions opened through it.

For an existing OpenID Connect review deployment, apply [migration 0008](services/api/migrations/0008_investigation_sessions.sql) as the same migration owner used for the review tables. Grant the login configured in `ENTERPRISEOPS_SESSION_ISSUER_DSN` execute access to the four functions listed at the end of the migration. Use the existing `/auth/review/callback` registration. Assignments use the same PostgreSQL run memberships as direct review links.

## Verify the application

```bash
npm --prefix apps/web run contracts:check
npm --prefix apps/web run typecheck
npm --prefix apps/web test
npm --prefix apps/web run build
```

The versioned investigation schemas live in [the OpenAPI contract](apps/web/src/contracts/investigation.openapi.yaml). The frontend uses generated types from that contract.

Run the evidence service tests after installing its requirements.

The workflow intake tests use a disposable PostgreSQL cluster when `initdb` and `pg_ctl` are available under a non-root account.

```bash
cd services/api
.venv/bin/python -m unittest discover -s tests -v
```

## Planned architecture

The planned stack uses Next.js and TypeScript for the web application, Python and FastAPI for backend services, PostgreSQL with pgvector for durable state and retrieval, and Redis for scoped caching and rate limits. The target deployment is Google Cloud.

The demonstration will use project-owned source integrations with synthetic customer data. Application services will enforce authorization and require approval of the exact proposed change before executing it in a simulator. Verification will check the resulting simulator state.

### Assess BigQuery schema readiness

Open **Data Readiness** in the dashboard and switch customers to inspect the two recorded synthetic reports. Northstar passes its schema contract. Contoso needs a typed event timestamp and time partitioning. Expand a check to inspect its expected and observed values.

From `services/api`, run the same assessment against example metadata with the API dependencies installed.

```bash
python -m enterpriseops_api.bigquery_readiness examples/readiness/contoso.contract.json --synthetic examples/readiness/contoso.metadata.json
```

For a live read, supply an operator-configured contract and omit `--synthetic`. Application Default Credentials need permission to read metadata on the selected table. The default read fetches table schema and ETag. Exit codes are 0 for a passing contract, 1 for failed checks and 2 for an input or read failure. For contracts with a freshness policy, add `--query-project PROJECT --dry-run` to estimate the scan. Omit `--dry-run` to measure the latest timestamp with the configured byte cap and an eight-second job timeout. A null aggregate means no timestamp in the lookback window (twice the allowed age). Set `unique_key` to a mapped string field to count missing keys and extra rows sharing a trimmed key in that window. [BigQuery table metadata](https://docs.cloud.google.com/bigquery/docs/reference/rest/v2/tables/get)

To save an assessment, apply the [report](services/api/migrations/0010_readiness_reports.sql) and [profile](services/api/migrations/0012_readiness_profiles.sql) migrations and pass `--save-for RUN_ID ACTION_ID ASSESSMENT_ID` to the command above. Set `ENTERPRISEOPS_READINESS_DSN` to a writer with schema usage and table `SELECT, INSERT`. Grant the review API `SELECT` on reports. See the [stage commands](services/readiness/README.md) to resume from a saved profile. Use a new UUID per assessment and reuse it on retry. Open **View saved readiness reports** from the assigned investigation to see its ten most recent assessments.

From an assigned investigation, open **Search incident history** to find synthetic incident records and runbooks. Results include a source reference and content hash. From the API environment in `services/api`, run `python -m enterpriseops_demo.evaluate_search` with PostgreSQL tools on PATH to reproduce the [lexical baseline](services/api/examples/retrieval/lexical-baseline.json) across 16 labeled queries.

Investigation search also supports matching by meaning with a local model and pgvector. See the [setup and measured comparison](services/api/optional/README.md).

Choose **Cited answer** in incident search to see a matching historical incident and runbook with source versions. The [two-tenant rehearsal](services/api/examples/retrieval/source-rehearsal.json) used synthetic data in BigQuery and Cloud Storage with a local PostgreSQL index.

The [frozen local benchmark](services/api/examples/benchmark/README.md) completed 111 of 120 synthetic incident tasks. Across 200 labeled queries, mean Recall@5 was 68.75% for keywords and 95.25% for vector search.
