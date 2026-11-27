# EnterpriseOps

Evidence-based incident investigation and enterprise integration readiness, with explicit approval before customer-system changes.

**Current state** · The web application covers incident investigation, the incident queue, approvals, and run history. The sample workspace uses synthetic deployment records and a browser simulator. Provisioned review runs support OpenID Connect sign-in, durable approvals, and simulator verification through a local worker. This flow has been verified with a test identity provider. The integration readiness workflow and cloud deployment are planned.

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
