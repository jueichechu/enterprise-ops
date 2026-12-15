# System design

## Public workspace

```mermaid
flowchart LR
    Visitor --> Web["Next.js on Cloud Run"]
    Web -->|Session cookie + scoped request| Route["Visitor route"]
    Route -->|Cloud SQL connector| DB[("PostgreSQL")]
    Web --> Recordings["Recorded investigations and evaluations"]
```

The [visitor route](../apps/web/src/app/demo/route.ts) serializes admission and session changes in a transaction. It rejects stale decisions and expires sessions after 30 minutes. A visitor can only change the simulated release in their own session. No live model or external customer connector is available here.

## Private workflow runtime

```mermaid
flowchart TD
    Reviewer -->|Sign in and review| Dashboard
    Dashboard --> API["FastAPI • authorization and evidence"]
    Caller --> Supervisor["Google ADK supervisor"]
    Supervisor -->|Scoped delegation| API
    Supervisor -->|A2A| Specialist["LangGraph incident specialist"]
    Specialist -->|Decision and MCP read| API
    Specialist --> Checkpoints[("PostgreSQL checkpoints")]
    Supervisor -->|Aggregate profile| Review["Optional CrewAI reviewer"]
    API -->|Admitted model calls| Model["Configured model provider"]
    API -->|Optional receipt lookup| Redis
    API --> State[("PostgreSQL business state")]
    Ingest["Scoped ingestion"] --> BQ["BigQuery"]
    Ingest --> GCS["Cloud Storage"]
    Ingest --> State
    API -->|Deployment evidence| GitHub
    Worker -->|Claim approved work| State
    Worker --> Simulator["Isolated release simulator"]
```

The diagram shows component relationships across separately exercised configurations. The public website runs independently. The [deployment rehearsal](../services/api/examples/incidents/private-rehearsal.json) used Vertex AI. The [multi-turn recording](../apps/web/src/app/runs/recorded-decisions.json) used the Gemini Developer API with local services.

## Why these boundaries

- **State.** PostgreSQL transactions bind a proposal version, human decision, queued work and execution receipts. The specialist can resume a checkpoint but cannot grant permission to execute. Redis holds expiring references to authorized results.
- **Delegation.** The direct and delegated baselines both completed 111 of 120 tasks. The specialist adds process overhead and supports checkpoint recovery. The optional readiness reviewer matched the rule-based checks on three profiles.
- **Retrieval.** The API restricts lexical and vector retrieval to assigned sources. Results carry source versions so the API can recheck citations after evidence changes.
- **Observability.** OpenTelemetry records execution metadata. The optional LangSmith export reconciles summary token counts without exporting evidence text. [Evaluation methodology](../services/api/examples/benchmark/README.md)

## Deployment

The [web release workflow](../.github/workflows/web.yml) tests an isolated database, builds the dashboard and verifies a candidate revision before routing traffic. Private [foundation](../infra/cloud-foundation) and [runtime](../infra/cloud-run) configurations are provisioned separately. Database migrations and provider activation require explicit operator action.
