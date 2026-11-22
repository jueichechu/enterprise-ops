# EnterpriseOps

Evidence-based incident investigation and enterprise integration readiness, with explicit approval before customer-system changes.

**Current state** · The product and architecture are specified. The next milestone is a runnable investigation screen with a typed API contract. The backend, source integrations, and cloud deployment are planned.

## Product

EnterpriseOps is designed to bring two workflows into one interface.

1. **Incident investigation.** Understand the impact, inspect evidence, review a proposed change, approve or reject it, and verify the resulting simulator state.
2. **Integration readiness.** Inspect source connectivity, schemas, freshness, access, and data quality before using customer data in an operational workflow.

Managers, administrators, and engineers will work with shared customer, incident, evidence, run, and approval records. A technical view will expose execution detail within each user's access permissions.

## Planned architecture

The planned stack uses Next.js and TypeScript for the web application, Python and FastAPI for backend services, PostgreSQL with pgvector for durable state and retrieval, and Redis for scoped caching and rate limits. The target deployment is Google Cloud.

The demonstration will use project-owned source integrations with synthetic customer data. Application services will enforce authorization and require approval of the exact proposed change before executing it in a simulator. Verification will check the resulting simulator state.
