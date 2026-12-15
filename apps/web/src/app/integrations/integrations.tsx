"use client";

import { IconActivity, IconBrandGithub, IconDatabase, IconDatabaseSearch, IconFolder, IconInfoCircle,
  IconLock, IconSparkles, IconStack2, IconStack3, type Icon } from "@tabler/icons-react";
import { useState } from "react";
import { StateMark } from "@/components/workflow-ui";
import { Records } from "@/components/records";
import { useWorkspace } from "@/components/workspace";

const verified = "Previously verified";
const benchmark = "Benchmark";
const systems: [Icon, string, string, string, string, string, string][] = [
  [IconBrandGithub, "GitHub", "Deployment history", verified, "Scoped repository read", "#1c2435",
    "The deployment reader was verified against a restricted repository. This workspace does not access visitor repositories."],
  [IconDatabaseSearch, "BigQuery", "Incident records and schemas", verified, "Two customer mappings", "#1a65df",
    "Readiness and retrieval checks used two customer mappings in BigQuery. The temporary dataset was removed after verification."],
  [IconFolder, "Cloud Storage", "Versioned runbooks", verified, "Update and deletion checks", "#1a65df",
    "Runbook retrieval was checked after a version change and a deletion. The temporary bucket was removed."],
  [IconDatabase, "Cloud SQL", "PostgreSQL session storage", "Live", "Isolated visitor sessions", "#2160c1",
    "PostgreSQL stores decisions and assessment results for 30-minute sessions. Each approval is bound to the selected customer and proposal version."],
  [IconStack2, "pgvector", "Similarity search", benchmark, "200 labeled queries", "#6755bd",
    "The local PostgreSQL index was evaluated against keyword search using the same 200 queries. Mean Recall@5 reached 0.9525."],
  [IconStack3, "Redis", "Summary caching", benchmark, "Two cache hits in five requests", "#c33431",
    "Redis held short-lived receipt references. The service rechecked permissions and evidence before reusing a summary."],
  [IconSparkles, "Vertex AI", "Incident tool selection", verified, "Private Cloud Run rehearsal", "#3057e5",
    "Two recorded tool selections used Gemini 3.1 Flash-Lite. Open Agent Runs to review recovery and escalation."],
  [IconActivity, "LangSmith", "Trace verification", benchmark, "15 matching receipts", "#0b7560",
    "The 15 OpenTelemetry traces matched the recorded input and output token counts, including two cache hits."],
];

export function Integrations({ cloudSql }: { cloudSql: boolean }) {
  const { demo, busy, error } = useWorkspace();
  const live = cloudSql && demo && !busy && !error;
  const [filter, setFilter] = useState("All systems");
  const rows = systems.map(([Icon, name, purpose, state, check, color, detail]) => {
    const status = state === "Live" && !live ? "Unavailable" : state;
    return { name, status, detail, cells: [
      <strong key="name" className="line"><span className="iconbox" style={{color, backgroundColor: color+"0c"}}><Icon size={20} /></span>{name}</strong>,
      purpose, <StateMark key="status" tone={status === "Live" ? "success" : status === "Unavailable" ? "stopped" : "recorded"}>
        {status}
      </StateMark>,
      <span key="check" className="muted">{check}</span>,
    ] };
  });
  const choices = ["All systems", live ? "Live" : "Unavailable", verified, benchmark];
  const selected = choices.includes(filter) ? filter : choices[1];
  const visible = (value: string) => rows.filter(row => value === choices[0] || row.status === value);
  return <article className="desk integrations">
    <div className="hero"><h1>Integrations</h1><p>Connection status and verification history for this workspace.</p></div>
    <div className="row filter-row">
      <div className="line filters">{choices.map(choice => <button key={choice} type="button" aria-pressed={selected === choice}
        className="button secondary" onClick={() => setFilter(choice)}>{choice} <span>{visible(choice).length}</span></button>)}</div>
      <span className="line muted"><IconLock size={16} />Read-only access</span>
    </div>
    <Records headers={["System", "Purpose", "Connection / use", "Verification"]} rows={visible(selected)} />
    <p className="line note"><IconInfoCircle size={17} />{live ? "Only Cloud SQL is connected to this session." : "No active Cloud SQL connection."} Other entries describe earlier checks and recorded benchmarks.</p>
  </article>;
}
