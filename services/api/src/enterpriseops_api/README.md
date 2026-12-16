# API modules

[main.py](main.py) mounts routers and supplies the configured adapters. Authorization is checked again on each request.

| Package | Responsibility |
| --- | --- |
| [auth](auth) | Signed-in identities and scoped sessions |
| [approvals](approvals) | Proposal views, review decisions and replacement requests |
| [incidents](incidents) | Investigation evidence, delegation, decision limits and runbook policy |
| [mcp](mcp) | Read-only tools restricted to an assigned proposal |
| [integrations](integrations) | BigQuery, GitHub, Cloud Storage and SQL Server adapters |
| [retrieval](retrieval) | Indexing, refresh, embeddings, ranking and citation checks |
| [inference](inference) | Provider requests, usage receipts and scoped Redis reuse |
| [readiness](readiness) | Profile collection, review delegation and saved reports |
| [workflows](workflows) | Transactional intake, dispatch, retries and worker delivery |
| [simulation](simulation) | Release ledger, rollback effects and verification |
